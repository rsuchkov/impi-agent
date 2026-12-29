# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AcpRuntime: the ``AgentRuntime`` over ACP adapter processes.

Returns ``AcpResult`` (an ``AgentResult``) and raises ``AcpError``/``AcpTimeout``
(``AgentError``/``AgentTimeout`` subclasses), so flows depend only on the agent
ports. Sessions live in the shared pool (``runtimes.common``); what is this
runtime's is the adapter — which program, in which home — and the session it
opens over the process's stdio.

Which ACP session a conversation is, and the mode a client chose for it, are
noted through ``SessionNotes`` — the application's store, beside the
conversation's record, where no process of the runtime can write. A driver
given none notes them in its own process: a conversation resumes and keeps
its mode across the processes this one starts, not across a restart.
"""

import asyncio
import dataclasses
import logging
import secrets
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from acp.schema import HttpHeader, HttpMcpServer

from crucible.confinement import Mechanism, ProcessScope
from crucible.ports.agent import AgentProfile
from crucible.ports.agent.confinement import ProcessScopes
from crucible.ports.agent.confirmation import BuiltinConfirmation
from crucible.ports.agent.runtime import (
    NO_DELTAS,
    Deltas,
    EventCallback,
    PromptImage,
    RuntimeStats,
    SessionProofs,
)
from crucible.ports.agent.session_control import (
    MODE_REFUSED_NO_SESSION,
    MODE_REFUSED_OFF,
    ModeRefused,
    SessionModes,
)
from crucible.ports.agent.session_notes import SessionNotes
from crucible.ports.agent.ui import UiBridge
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.adapters.base import ENGINE_SERVER_NAME
from crucible.runtimes.acp.errors import AcpUnavailable
from crucible.runtimes.acp.events import AcpResult
from crucible.runtimes.acp.opening import system_prompt_text
from crucible.runtimes.acp.profiles import (
    AcpProfile,
    require_acp_profile,
    spawn_fingerprint,
)
from crucible.runtimes.acp.sdk_logging import quiet_unhandled_notifications
from crucible.runtimes.acp.session import AcpSession
from crucible.runtimes.common.environment import process_environment
from crucible.runtimes.common.homes import runtime_home, skills_kit
from crucible.runtimes.common.limits import TurnLimits
from crucible.runtimes.common.memory import forget_conversation_memory, safe_session_id
from crucible.runtimes.common.pool import SessionPool
from crucible.runtimes.common.process import RuntimeProcess
from crucible.runtimes.common.project_instructions import ProjectInstructions
from crucible.runtimes.common.scope import runtime_scope
from crucible.runtimes.common.session_notes import InMemorySessionNotes

logger = logging.getLogger(__name__)

# How long the program is given for what it does from its command line.
PROGRAM_RUN_TIMEOUT_S = 30.0

SessionFactory = Callable[[AcpProfile, str | None, str | None], Awaitable[AcpSession]]


@dataclass(frozen=True)
class _Prepared:
    """What a process of an agent is started with."""

    command: list[str]
    env: dict[str, str]
    scope: ProcessScope | None
    home: Path
    # The engine's directory beside the home, with what the adapter laid out
    # there for the agent; None when nothing was.
    kit: Path | None
    # The directory it is opened in.
    cwd: Path


def _limits(profile: AcpProfile) -> TurnLimits:
    """What the profile says a turn may spend. No token budget: the adapter
    reports the spend when the turn ends, too late to stop it, and a profile
    asking for one is refused at build."""
    return TurnLimits(
        timeout=profile.timeout, idle_timeout=profile.idle_timeout, wrap_up_after=profile.wrap_up_after, tokens_per_turn=0,
    )


class AcpRuntime:
    """Concrete ``AgentRuntime`` backed by an ACP adapter."""

    def __init__(
        self,
        adapter: Adapter,
        *,
        session_dir: str,
        homes_dir: str,
        session_proofs: SessionProofs | None = None,
        session_notes: SessionNotes | None = None,
        max_concurrent_sessions: int = 4,
        max_sessions_per_agent: int = 0,
        idle_ttl: float = 1800.0,
        acquire_timeout: float = 120.0,
        evict_idle_on_pressure: bool = True,
        cancel_grace: float = 10.0,
        extra_env: dict[str, str] | None = None,
        inherit: tuple[str, ...] = (),
        scopes: ProcessScopes | None = None,
        mechanism: Mechanism | None = None,
        session_factory: SessionFactory | None = None,
        version: str = "",
        pool: SessionPool[AcpSession] | None = None,
        profile_of: Callable[[str], AgentProfile | None] | None = None,
        ui_bridge: UiBridge | None = None,
        builtin_confirmation: BuiltinConfirmation | None = None,
    ) -> None:
        if not session_dir or not homes_dir:
            raise ValueError(
                "AcpRuntime needs session_dir (where a conversation's memory from another runtime is forgotten) "
                "and homes_dir (the adapters' homes)"
            )
        self._adapter = adapter
        self._project_instructions = ProjectInstructions()
        quiet_unhandled_notifications()
        # Resolved here, as pi's host resolves its own: the adapter's process
        # runs in the agent's directory, not the engine's, and a relative
        # DATA_DIR would hand it a home of its own making there — without
        # the login, and in the agent's tree.
        self._session_dir = Path(session_dir).resolve()
        self._homes_dir = Path(homes_dir).resolve()
        # Issues each process the proof of its session that the tool server
        # asks for beside the agent's token (the profile's ``tool_door``);
        # None = the server keeps no proofs.
        self._proofs = session_proofs
        # Which ACP session each conversation is, and the mode a client chose
        # for it: the application's store, or this process's own.
        self._notes: SessionNotes = session_notes if session_notes is not None else InMemorySessionNotes()
        # Where a form the model puts to the person is asked: a card in the
        # conversation. None = nobody to ask, and no form is offered.
        self._ui = ui_bridge
        # Where a person is asked about a built-in call the profile names
        # (``runtime.confirm``): a card in the conversation. None = nobody to
        # ask, and every such call is refused.
        self._confirmation = builtin_confirmation
        # Forwarded into every process: what the engine grants its agents (the
        # model key among it, which the adapter puts under its own name).
        self._extra_env = extra_env or {}
        self._inherit = tuple(inherit)
        self._scopes = scopes
        # What holds a process to its scope; None = Landlock.
        self._mechanism = mechanism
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
            proofs=session_proofs,
            scopes=scopes,
        )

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
        deltas: Deltas = NO_DELTAS,
        as_command: bool = False,
    ) -> AcpResult:
        acp_profile = require_acp_profile(profile)
        session_id = safe_session_id(session_id)
        self._profiles[acp_profile.name] = acp_profile
        if cwd and acp_profile.project_instructions:
            acp_profile = dataclasses.replace(acp_profile, append_system_prompt=await self._project_instructions.added_to(
                acp_profile.append_system_prompt, agent=acp_profile.name, folder=cwd,
            ))

        async def turn(session: AcpSession) -> AcpResult:
            return await session.prompt(
                message, limits=_limits(acp_profile), images=images, on_event=on_event, deltas=deltas,
                as_command=as_command,
            )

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

    async def has_memory(self, agent: str, session_id: str) -> bool:
        session_id = safe_session_id(session_id)
        return self._pool.holds(session_id) or bool(await self._resume_id(agent, session_id))

    async def memory_updated_at(self, agent: str, session_id: str) -> datetime | None:
        """When the conversation's session was last noted — after each turn."""
        note = await self._notes.session_note(agent, safe_session_id(session_id))
        if note is None or not note.resume_id or not note.resume_noted_at:
            return None
        try:
            return datetime.fromisoformat(note.resume_noted_at)
        except ValueError:
            return None

    async def reset(self, agent: str, session_id: str) -> None:
        """Forget the conversation: the adapter's session goes (``session/delete``
        on the live session or on one opened for the purpose, or the program's
        own command where it has one, no session opened), then the
        engine's note of it (``SessionNotes``: the session's id and the mode a
        client chose) and the conversation's directory. Without a
        profile to open a session with — the agent has not run here and the
        application has none for it (removed, or its profile does not load) —
        the note alone goes, and the adapter's transcript is left in its home."""
        session_id = safe_session_id(session_id)
        await self.cancel(session_id)
        profile = self._profiles.get(agent) or self._known_profile(agent)
        remembered = await self._resume_id(agent, session_id)
        noted = bool(remembered)
        if profile is not None and noted and self._adapter.delete_command(remembered):
            await self._delete_remembered(profile, session_id, remembered)
        elif profile is not None and (noted or self._pool.holds(session_id)):
            try:
                await self._pool.run(
                    agent, session_id, fingerprint=spawn_fingerprint(profile), cwd=None,
                    start=lambda: self._factory(profile, session_id, None), turn=lambda session: session.forget(),
                )
            except Exception as exc:  # noqa: BLE001 - the note goes whatever the adapter did
                logger.warning("agent %s: session %s was not deleted on the adapter's side: %s", agent, session_id, exc)
        elif profile is None and noted:
            logger.warning(
                "agent %s has no profile to open a session with; conversation %s is forgotten here, "
                "its transcript stays in the adapter's home", agent, session_id,
            )
        async with self._pool.lock(session_id):
            await self._pool.drop(session_id)
            # The note, id and mode — gone already when the session forgot it
            # — and whatever another runtime kept on disk before the agent
            # moved to this one.
            await self._notes.forget_session_note(agent, session_id)
            forget_conversation_memory(self._session_dir, agent, session_id)
        logger.info("reset session %s", session_id)

    async def drop_session(self, agent: str, session_id: str) -> bool:
        """End the conversation's live process, keeping its memory (``RuntimeControl``)."""
        return await self._pool.drop_live(safe_session_id(session_id))

    async def join_turn(self, session_id: str, text: str) -> bool:
        return await self._pool.join(safe_session_id(session_id), text)

    async def cancel(self, session_id: str) -> bool:
        return await self._pool.cancel(safe_session_id(session_id))

    def passes_commands(self, profile: AgentProfile) -> bool:
        return isinstance(profile, AcpProfile) and profile.session_control

    async def set_mode(self, agent: str, session_id: str, mode: str) -> SessionModes:
        """Put the conversation's live session in ``mode`` (``RuntimeControl``),
        noted for a later process. With no session live in this process,
        ``no_session``: which modes the runtime offers is the live session's
        to say, and a mode only noted here would not reach a session of the
        conversation live in another process, while the answer said it was
        set."""
        session = self._pool.live(safe_session_id(session_id))
        if isinstance(session, AcpSession) and session.usable:
            return await session.set_mode(mode)
        profile = self._profiles.get(agent) or self._known_profile(agent)
        if profile is not None and not profile.session_control:
            raise ModeRefused(MODE_REFUSED_OFF, f"agent {agent}: runtime.session_control is off; its session's mode is not a client's to set")
        raise ModeRefused(MODE_REFUSED_NO_SESSION, f"agent {agent}: no live session of this conversation; run a turn first")

    def stats(self) -> RuntimeStats:
        return self._pool.stats()

    # -- TurnClock -------------------------------------------------------------------

    def human_wait(self, session_id: str) -> AbstractAsyncContextManager[None]:
        return self._pool.human_wait(safe_session_id(session_id))

    # -- internals -------------------------------------------------------------------

    async def _delete_remembered(self, profile: AcpProfile, session_id: str, remembered: str) -> None:
        """Delete a conversation's session by command, its process ended first
        or it would write the session back as it leaves."""
        async with self._pool.lock(session_id):
            await self._pool.drop(session_id)
            try:
                prepared = await self._prepare(profile, session_id, None)
            except Exception as exc:  # noqa: BLE001 - the note goes whatever could not be made ready
                logger.warning("agent %s: session %s was not deleted: %s", profile.name, remembered, exc)
                return
            try:
                await self._delete_by_command(profile, prepared, remembered)
            finally:
                self._release(profile.name, prepared.scope)

    async def _resume_id(self, agent: str, session_id: str) -> str:
        note = await self._notes.session_note(agent, session_id)
        return note.resume_id if note is not None else ""

    def _known_profile(self, agent: str) -> AcpProfile | None:
        """The application's profile for an agent that has not run here —
        None when it has none, or the profile is another driver's or another
        adapter's."""
        if self._profile_of is None:
            return None
        profile = self._profile_of(agent)
        return profile if isinstance(profile, AcpProfile) and profile.adapter == self._adapter.kind else None

    async def _prepare(self, profile: AcpProfile, safe_id: str | None, cwd: str | None) -> _Prepared:
        """Make ready what a process of ``profile`` runs on — its home, its
        kit, its environment, what it may touch. The scope is the caller's to
        release (``_release``)."""
        home = runtime_home(self._homes_dir, profile.name, self._adapter.kind)
        # The agent's skills, as a kit of the runtime's own: the engine's
        # directory beside the home, which the process reads and cannot write.
        kit: Path | None = None
        if profile.skills or not self._adapter.traits.takes_system_prompt:
            kit = skills_kit(self._homes_dir, profile.name, self._adapter.kind)
            self._adapter.lay_out_skills(kit, profile.name, profile.skills)
        # Shared env, then this agent's own: what the engine grants, under the
        # engine's names and the adapter's.
        granted = {**self._extra_env, **profile.env}
        self._adapter.prepare_home(home, granted)
        builtins = self._adapter.builtin_tools(profile.tools, skills=bool(profile.skills))
        env = process_environment(
            env={**granted, **self._adapter.environment(home, granted, builtins)},
            inherit=(*self._inherit, *profile.inherit), inherit_all=profile.inherit_all,
        )
        # Absolute, as the protocol asks of a session's cwd.
        working_dir = (Path(cwd) if cwd else profile.config_dir).resolve()
        # The agent as files, for a runtime that takes it so: named to the
        # process, which is then opened where the files are.
        layout = self._adapter.lay_out_agent(
            kit, prompt=system_prompt_text(profile), builtins=builtins, skills=profile.skills, working_dir=working_dir,
        ) if kit is not None else None
        if layout is None and not self._adapter.traits.takes_system_prompt:
            raise AcpUnavailable(
                f"agent {profile.name}: the {self._adapter.kind} adapter takes no system prompt and laid no agent out, "
                "so its SYSTEM.md could not be handed to it"
            )
        opened_in = layout.cwd if layout is not None else working_dir
        command = [*self._adapter.command(), *(layout.arguments if layout is not None else ())]
        application = await self._scopes.scope_for(profile.name, safe_id, cwd=cwd) if self._scopes else None
        scope = (
            runtime_scope(
                application, program=self._adapter.program,
                readable=[profile.config_dir, *(Path(skill) for skill in profile.skills), *([kit] if kit else [])],
                writable=[home],
                granted=granted, env=env, urls=[profile.tool_door.url] if profile.tool_door else [],
            )
            if application is not None else None
        )
        if scope is not None:
            # The scope's variables name paths on this filesystem — its scratch
            # TMPDIR and HOME, its files directory, its shared directories —
            # and the process runs with them in place of the engine's, which,
            # confined, it could not so much as read.
            # A runtime that finds its own files by HOME alone keeps its own.
            env = {**env, **scope.env, **self._adapter.fixed_environment(home)}
            if self._mechanism is not None and self._mechanism.root_inside:
                env.update(self._adapter.environment_as_root())
        return _Prepared(command=command, env=env, scope=scope, home=home, kit=kit, cwd=opened_in)

    def _release(self, agent: str, scope: ProcessScope | None) -> None:
        if self._scopes is not None and scope is not None:
            self._scopes.release(agent, scope)

    async def _run_program(self, prepared: _Prepared, arguments: Sequence[str]) -> None:
        """The program run for one thing it does only from its command line —
        in the environment and under the confinement its sessions run in."""
        process = await RuntimeProcess.spawn(
            arguments, env=prepared.env, cwd=prepared.cwd, scope=prepared.scope, mechanism=self._mechanism,
        )
        await process.finish(PROGRAM_RUN_TIMEOUT_S)

    async def _delete_by_command(self, profile: AcpProfile, prepared: _Prepared, acp_session_id: str) -> None:
        """Delete a session through the program's command line, and what that
        leaves in the home. What was not deleted is said, and nothing fails."""
        try:
            await self._run_program(prepared, self._adapter.delete_command(acp_session_id))
            await asyncio.to_thread(self._adapter.delete_leftovers, prepared.home, acp_session_id)
        except Exception as exc:  # noqa: BLE001 - the conversation goes on whatever stayed behind
            logger.warning("agent %s: session %s was not deleted: %s", profile.name, acp_session_id, exc)

    async def _spawn_session(self, profile: AcpProfile, session_id: str | None, cwd: str | None) -> AcpSession:
        safe_id = safe_session_id(session_id) if session_id else None
        # The engine's tools are the tool server's, reached as an MCP server
        # the session is told about. The process proves its session there, a
        # memoryless run under an id of its own that no conversation resolves
        # to, as pi's processes do.
        door = profile.tool_door
        proof_id = (safe_id or safe_session_id(f"{profile.name}--oneshot-{secrets.token_hex(6)}")) if door else ""
        prepared = await self._prepare(profile, safe_id, cwd)
        try:
            process = await RuntimeProcess.spawn(
                prepared.command, env=prepared.env, cwd=prepared.cwd, scope=prepared.scope,
                mechanism=self._mechanism,
            )
        except FileNotFoundError as exc:
            self._release(profile.name, prepared.scope)
            raise AcpUnavailable(f"{self._adapter.program} is not installed, or not on PATH") from exc
        except BaseException:
            self._release(profile.name, prepared.scope)
            raise
        engine_server: HttpMcpServer | None = None
        if door is not None:
            proof = self._proofs.issue(proof_id) if self._proofs is not None else ""
            engine_server = HttpMcpServer(
                type="http", name=ENGINE_SERVER_NAME, url=door.mcp_url,
                headers=[HttpHeader(name=name, value=value) for name, value in door.headers(proof_id, proof).items()],
            )

        async def delete_session(acp_session_id: str) -> None:
            await self._delete_by_command(profile, prepared, acp_session_id)

        session = AcpSession(
            process, profile=profile, adapter=self._adapter, session_id=safe_id or "",
            notes=self._notes if safe_id else None, home=prepared.home, cwd=prepared.cwd, kit=prepared.kit,
            delete_session=delete_session, process_scope=prepared.scope, version=self._version,
            engine_server=engine_server, proof_session_id=proof_id, ui_bridge=self._ui,
            confirmation=self._confirmation,
        )
        try:
            await session.open()
        except BaseException:
            await session.close()
            if self._proofs is not None and proof_id:
                self._proofs.revoke(proof_id)
            self._release(profile.name, prepared.scope)
            raise
        return session
