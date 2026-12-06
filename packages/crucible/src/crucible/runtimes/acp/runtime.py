"""AcpRuntime: the ``AgentRuntime`` over ACP adapter processes.

Returns ``AcpResult`` (an ``AgentResult``) and raises ``AcpError``/``AcpTimeout``
(``AgentError``/``AgentTimeout`` subclasses), so flows depend only on the agent
ports. Sessions live in the shared pool (``runtimes.common``); what is this
runtime's is the adapter — which program, in which home — and the session it
opens over the process's stdio.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
from pathlib import Path

from crucible.ports.agent import AgentProfile
from crucible.ports.agent.confinement import ProcessScopes
from crucible.ports.agent.runtime import EventCallback, PromptImage, RuntimeStats
from crucible.ports.tool_service import ToolService
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.errors import AcpUnavailable
from crucible.runtimes.acp.events import AcpResult
from crucible.runtimes.acp.profiles import (
    AcpProfile,
    require_acp_profile,
    spawn_fingerprint,
)
from crucible.runtimes.acp.session import SESSION_MAP_FILE, AcpSession
from crucible.runtimes.common.environment import process_environment
from crucible.runtimes.common.homes import runtime_home
from crucible.runtimes.common.limits import TurnLimits
from crucible.runtimes.common.memory import conversation_memory_dir, safe_session_id
from crucible.runtimes.common.pool import SessionPool
from crucible.runtimes.common.process import RuntimeProcess
from crucible.runtimes.common.scope import runtime_scope

logger = logging.getLogger(__name__)

SessionFactory = Callable[[AcpProfile, str | None, str | None], Awaitable[AcpSession]]

# Where an adapter finds the agent's skills in its home: a link per skill,
# named as the skill's directory is, pointing at the directory the profile
# names. Rebuilt at every spawn, so a skill taken out of the profile goes.
SKILLS_DIR = "skills"


def _limits(profile: AcpProfile) -> TurnLimits:
    """What the profile says a turn may spend. No token budget: the adapter
    reports the spend when the turn ends, too late to stop it, and a profile
    asking for one is refused at build."""
    return TurnLimits(
        timeout=profile.timeout, idle_timeout=profile.idle_timeout, wrap_up_after=profile.wrap_up_after, tokens_per_turn=0,
    )


def link_skills(skills_dir: Path, skills: Sequence[str]) -> None:
    """``skills_dir`` holds a link per skill in ``skills`` and nothing else of
    the engine's: links left from an earlier profile go, anything that is not
    a link stays (it is the adapter's, or a person's)."""
    skills_dir.mkdir(parents=True, exist_ok=True)
    wanted = {Path(skill).name: Path(skill) for skill in skills}
    if len(wanted) != len(skills):
        logger.warning("skills share a directory name; only one of each name is linked: %s", sorted(wanted))
    for entry in skills_dir.iterdir():
        if entry.is_symlink() and (entry.name not in wanted or entry.readlink() != wanted[entry.name]):
            entry.unlink()
    for name, target in wanted.items():
        link = skills_dir / name
        if not link.exists() and not link.is_symlink():
            link.symlink_to(target, target_is_directory=True)


class AcpRuntime:
    """Concrete ``AgentRuntime`` backed by an ACP adapter."""

    def __init__(
        self,
        adapter: Adapter,
        *,
        session_dir: str,
        homes_dir: str,
        tools: ToolService | None = None,
        max_concurrent_sessions: int = 4,
        max_sessions_per_agent: int = 0,
        idle_ttl: float = 1800.0,
        acquire_timeout: float = 120.0,
        evict_idle_on_pressure: bool = True,
        cancel_grace: float = 10.0,
        extra_env: dict[str, str] | None = None,
        inherit: tuple[str, ...] = (),
        scopes: ProcessScopes | None = None,
        session_factory: SessionFactory | None = None,
        version: str = "",
        pool: SessionPool[AcpSession] | None = None,
        profile_of: Callable[[str], AgentProfile | None] | None = None,
    ) -> None:
        if not session_dir or not homes_dir:
            raise ValueError("AcpRuntime needs session_dir (where it notes each conversation's session) and homes_dir (the adapters' homes)")
        self._adapter = adapter
        self._session_dir = Path(session_dir)
        self._homes_dir = Path(homes_dir)
        # The engine's tools, served to every session on its own connection;
        # None = the agents have no typed tools.
        self._tools = tools
        # Forwarded into every process: what the engine grants its agents (the
        # model key among it, which the adapter puts under its own name).
        self._extra_env = extra_env or {}
        self._inherit = tuple(inherit)
        self._scopes = scopes
        self._version = version
        self._factory = session_factory or self._spawn_session
        # The profile each agent last ran with, and the application's answer
        # for an agent that has not run yet: what a conversation is forgotten
        # through when no session of it is live (``reset``).
        self._profiles: dict[str, AcpProfile] = {}
        self._profile_of = profile_of
        # The pool of live sessions: the driver's own with the bounds given,
        # or one the application shares between its runtime drivers, whose
        # bounds — and reaper, and closing — are then the application's.
        self._owns_pool = pool is None
        self._pool: SessionPool[AcpSession] = pool if pool is not None else SessionPool(
            capacity=max_concurrent_sessions,
            per_agent=max_sessions_per_agent,
            idle_ttl=idle_ttl,
            acquire_timeout=acquire_timeout,
            evict_idle_on_pressure=evict_idle_on_pressure,
            cancel_grace=cancel_grace,
            proofs=None,
            scopes=scopes,
        )

    def serve(self, tools: ToolService | None) -> None:
        """The engine's tools, served to every session opened from now on — for
        an application whose tools are built over its running agents, after the
        runtime they run on. None: no typed tools."""
        self._tools = tools

    # -- AgentRuntime ------------------------------------------------------------

    async def run_stateful(
        self,
        profile: AgentProfile,
        session_id: str,
        message: str,
        *,
        on_event: EventCallback | None = None,
        cwd: str | None = None,
        images: Sequence[PromptImage] = (),
    ) -> AcpResult:
        acp_profile = require_acp_profile(profile)
        session_id = safe_session_id(session_id)
        self._profiles[acp_profile.name] = acp_profile

        async def turn(session: AcpSession) -> AcpResult:
            return await session.prompt(message, limits=_limits(acp_profile), images=images, on_event=on_event)

        result = await self._pool.run(
            acp_profile.name, session_id,
            fingerprint=spawn_fingerprint(acp_profile), cwd=cwd,
            start=lambda: self._factory(acp_profile, session_id, cwd), turn=turn,
        )
        logger.info(
            "acp turn: session=%s profile=%s %.1fs tools=%d text=%d chars stop=%s model=%s",
            session_id, acp_profile.name, result.duration_s, len(result.tool_calls), len(result.text),
            result.stop_reason, result.model or "-",
        )
        return result

    async def run_stateless(
        self,
        profile: AgentProfile,
        message: str,
        *,
        on_event: EventCallback | None = None,
        images: Sequence[PromptImage] = (),
    ) -> AcpResult:
        acp_profile = require_acp_profile(profile)
        return await self._pool.run_once(
            acp_profile.name,
            start=lambda: self._factory(acp_profile, None, None),
            turn=lambda session: session.prompt(message, limits=_limits(acp_profile), images=images, on_event=on_event),
        )

    def start(self) -> None:
        """Begin the reaper — of the driver's own pool; a shared one is the
        application's to start."""
        if self._owns_pool:
            self._pool.start_reaper()

    async def close(self) -> None:
        if self._owns_pool:
            await self._pool.close()

    async def drop_agent_sessions(self, agent: str) -> int:
        """Drop an agent's idle sessions so its next turn opens a fresh one —
        hot-reload: the system prompt and the skills are read at spawn. The
        adapter keeps the conversation, so the fresh session resumes it."""
        return await self._pool.drop_idle(agent)

    # -- RuntimeControl ------------------------------------------------------------

    def has_memory(self, agent: str, session_id: str) -> bool:
        session_id = safe_session_id(session_id)
        return self._pool.holds(session_id) or self._map_of(agent, session_id).is_file()

    def memory_updated_at(self, agent: str, session_id: str) -> datetime | None:
        """When the conversation's session was last noted — after each turn."""
        noted = self._map_of(agent, safe_session_id(session_id))
        if not noted.is_file():
            return None
        return datetime.fromtimestamp(noted.stat().st_mtime, tz=timezone.utc)

    async def reset(self, agent: str, session_id: str) -> None:
        """Forget the conversation: the adapter's session goes (``session/delete``
        on the live session, or on one opened for the purpose), then the
        engine's note of it. Without a profile to open a session with — the
        agent has not run since the engine started — the note alone goes, and
        the adapter's transcript is left in its home."""
        session_id = safe_session_id(session_id)
        await self.cancel(session_id)
        profile = self._profiles.get(agent) or self._known_profile(agent)
        if profile is not None and self.has_memory(agent, session_id):
            try:
                await self._pool.run(
                    agent, session_id, fingerprint=spawn_fingerprint(profile), cwd=None,
                    start=lambda: self._factory(profile, session_id, None), turn=lambda session: session.forget(),
                )
            except Exception as exc:  # noqa: BLE001 - the note goes whatever the adapter did
                logger.warning("agent %s: session %s was not deleted on the adapter's side: %s", agent, session_id, exc)
        elif profile is None and self._map_of(agent, session_id).is_file():
            logger.warning(
                "agent %s has not run since the engine started; conversation %s is forgotten here, "
                "its transcript stays in the adapter's home", agent, session_id,
            )
        async with self._pool.lock(session_id):
            await self._pool.drop(session_id)
            self._map_of(agent, session_id).unlink(missing_ok=True)
        logger.info("reset session %s", session_id)

    async def join_turn(self, session_id: str, text: str) -> bool:
        return await self._pool.join(safe_session_id(session_id), text)

    async def cancel(self, session_id: str) -> bool:
        return await self._pool.cancel(safe_session_id(session_id))

    def stats(self) -> RuntimeStats:
        return self._pool.stats()

    # -- TurnClock -------------------------------------------------------------------

    def human_wait(self, session_id: str) -> AbstractAsyncContextManager[None]:
        return self._pool.human_wait(safe_session_id(session_id))

    # -- internals -------------------------------------------------------------------

    def _map_of(self, agent: str, session_id: str) -> Path:
        return conversation_memory_dir(self._session_dir, agent, session_id) / SESSION_MAP_FILE

    def _known_profile(self, agent: str) -> AcpProfile | None:
        """The application's profile for an agent that has not run here —
        None when it has none, or the profile is another driver's."""
        if self._profile_of is None:
            return None
        profile = self._profile_of(agent)
        return profile if isinstance(profile, AcpProfile) else None

    async def _spawn_session(self, profile: AcpProfile, session_id: str | None, cwd: str | None) -> AcpSession:
        safe_id = safe_session_id(session_id) if session_id else None
        home = runtime_home(self._homes_dir, profile.name, self._adapter.kind)
        link_skills(home / SKILLS_DIR, profile.skills)
        # Shared env, then this agent's own: what the engine grants, under the
        # engine's names and the adapter's.
        granted = {**self._extra_env, **profile.env}
        env = process_environment(
            env={**granted, **self._adapter.environment(home, granted)},
            inherit=(*self._inherit, *profile.inherit), inherit_all=profile.inherit_all,
        )
        memory_dir = conversation_memory_dir(self._session_dir, profile.name, safe_id) if safe_id else None
        working_dir = Path(cwd) if cwd else profile.config_dir
        application = await self._scopes.scope_for(profile.name, safe_id, cwd=cwd) if self._scopes else None
        scope = (
            runtime_scope(
                application, program=self._adapter.program,
                readable=[profile.config_dir, *(Path(skill) for skill in profile.skills)],
                writable=[home, *([memory_dir] if memory_dir else [])],
                granted=granted, env=env,
            )
            if application is not None else None
        )
        try:
            process = await RuntimeProcess.spawn(self._adapter.command(), env=env, cwd=working_dir, scope=scope)
        except FileNotFoundError as exc:
            if self._scopes is not None and scope is not None:
                self._scopes.release(profile.name, scope)
            raise AcpUnavailable(f"{self._adapter.program} is not installed, or not on PATH") from exc
        except BaseException:
            if self._scopes is not None and scope is not None:
                self._scopes.release(profile.name, scope)
            raise
        session = AcpSession(
            process, profile=profile, adapter=self._adapter, tools=self._tools, session_id=safe_id or "",
            memory_dir=memory_dir, cwd=working_dir, process_scope=scope, version=self._version,
        )
        try:
            await session.open()
        except BaseException:
            await session.close()
            if self._scopes is not None and scope is not None:
                self._scopes.release(profile.name, scope)
            raise
        return session
