# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""PiRuntime: the pi driver's ``AgentRuntime`` — what a pi process is started
with, and pi's memory on disk.

The concrete :class:`crucible.ports.agent.AgentRuntime` — platform-agnostic (a session
id is an opaque key chosen by the caller; the SQLite inventory and pi's on-disk
sessions stay in agreement because neither derives its own).

- ``run_stateful``  — one persistent pi session per conversation; pi keeps the
  memory on disk under ``session_id``. Turns on one session are serialized.
- ``run_stateless`` — a fresh ``--no-session`` process per call, closed right
  after; no memory.

The sessions themselves — how many are alive, which is dropped, restarted,
reaped or cancelled — are the shared pool's (``runtimes.common.pool``); this
module tells it how a pi process is started (:class:`SpawnRequest`, the
extensions and environment pi needs) and what pi keeps on disk. WHERE a process
runs is not its business either: it hands the request to a host. The default
host starts a child process here, which is what always happened; another may
run it elsewhere.
"""

import dataclasses
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
from pathlib import Path

from crucible.confinement import Mechanism, landlock_abi
from crucible.ports.agent.confinement import ProcessScopes
from crucible.ports.agent.envelope import ENVELOPE_NOTE
from crucible.ports.agent.runtime import (
    MODEL_PROXY_ENV,
    NO_DELTAS,
    AgentProfile,
    Deltas,
    PromptImage,
    RuntimeStats,
    SessionProofs,
)
from crucible.ports.agent.session_control import (
    MODE_REFUSED_OFF,
    ModeRefused,
    SessionModes,
)
from crucible.ports.agent.ui import UiBridge
from crucible.runtimes.common.limits import TurnLimits
from crucible.runtimes.common.memory import (
    forget_conversation_memory,
    safe_session_id,
    session_files,
)
from crucible.runtimes.common.pool import SessionPool
from crucible.runtimes.common.project_instructions import ProjectInstructions
from crucible.runtimes.pi.hosts import HostRouter, LocalHost
from crucible.runtimes.pi.profiles import PiProfile, require_pi_profile
from crucible.runtimes.pi.session import EventCallback, PiResult, PiRpcSession
from crucible.runtimes.pi.spawn import SpawnRequest

logger = logging.getLogger(__name__)

# The per-session secret's name in the process environment: beside
# RUNTIME_SESSION_ID, and what lets the tool server believe that id.
SESSION_PROOF_ENV = "TOOL_SESSION_PROOF"
# The fallback extension ships with the driver, like the tool bridge, and is
# loaded for a profile that names fallback models — by this runtime itself, so
# an application cannot forget it. It reads its chain from FALLBACK_MODELS_ENV.
FALLBACK_EXTENSION_PATH = Path(__file__).with_name("extension") / "fallback.ts"
# The loop guard ships the same way: loaded for an agent whose profile turns it
# on, with the profile's value handed on as JSON — the limits, their defaults
# and what they mean are the extension's.
LOOP_GUARD_EXTENSION_PATH = Path(__file__).with_name("extension") / "loopguard.ts"
# The model proxy's side in the process: loaded for a process started with the
# proxy's route (MODEL_PROXY_ENV), which calls its model through the engine.
MODEL_PROXY_EXTENSION_PATH = Path(__file__).with_name("extension") / "modelproxy.ts"
LOOP_GUARD_ENV = "RUNTIME_LOOP_GUARD"
FALLBACK_MODELS_ENV = "RUNTIME_FALLBACK_MODELS"
FALLBACK_ON_ENV = "RUNTIME_FALLBACK_ON"
# The built-ins a person is asked about before each call (CSV of names, of the
# tools the profile still allows): the tool bridge asks the tool server about
# each call of one, and blocks it short of a yes. Set only when there are any.
CONFIRM_ENV = "TOOL_CONFIRM"
# Granted to every process, wherever it runs. PI_OFFLINE stops the runtime's
# own network calls — its version check, downloading rg/fd, installing a
# package its settings name; a model call is not one of them.
_ALWAYS_GRANTED = {"PI_OFFLINE": "1"}

# (profile, session_id_or_None, cwd_or_None) -> a started session. No listener
# here on purpose: events are a per-turn concern and travel with each prompt.
SessionFactory = Callable[[PiProfile, str | None, str | None], Awaitable[PiRpcSession]]


def _appended_system_prompt(profile: PiProfile) -> str:
    """What follows the agent's own system prompt: how its prompts are framed,
    then the profile's own addition (a gateway's formatting rules)."""
    parts = (ENVELOPE_NOTE if profile.envelope_note else "", profile.append_system_prompt)
    return "\n\n".join(part for part in parts if part)


def _fallback_chain(profile: PiProfile) -> tuple[str, ...]:
    """The models the process may move on to, in order: without the profile's
    own (the extension moves past the model that failed, so its own model in
    the list would send a turn back to where it failed) and without repeats."""
    own = f"{profile.provider}/{profile.model}" if profile.provider and profile.model else None
    return tuple(dict.fromkeys(ref for ref in profile.fallback_models if ref != own))


def spawn_fingerprint(profile: PiProfile) -> str:
    """What a process was started with, as one string: everything in the
    profile the runtime bakes into the process at spawn — its tools, skills,
    model, environment, system prompt additions — and nothing it reads per
    turn (the timeout). Two profiles with the same fingerprint start the same
    process; a session whose profile stops matching is restarted. A digest,
    so the environment's secrets never appear in a log that names it."""
    baked = {
        "config_dir": str(profile.config_dir),
        "tools": list(profile.tools),
        "builtins_to_confirm": list(profile.builtins_to_confirm),
        "skills": list(profile.skills),
        "provider": profile.provider,
        "model": profile.model,
        "env": sorted(profile.env.items()),
        "env_files": sorted(profile.env_files.items()),
        "inherit": list(profile.inherit),
        "inherit_all": profile.inherit_all,
        "system_prompt_mode": profile.system_prompt_mode,
        "append_system_prompt": profile.append_system_prompt,
        "envelope_note": profile.envelope_note,
        "fallback_models": list(profile.fallback_models),
        "fallback_on": list(profile.fallback_on),
        "thinking": profile.thinking,
        "loop_guard": profile.loop_guard,
    }
    return hashlib.sha256(json.dumps(baked, sort_keys=True).encode()).hexdigest()


def _limits(profile: PiProfile) -> TurnLimits:
    """What the profile says a turn may spend."""
    return TurnLimits(
        timeout=profile.timeout, idle_timeout=profile.idle_timeout,
        wrap_up_after=profile.wrap_up_after, tokens_per_turn=profile.tokens_per_turn,
    )


class PiRuntime:
    """Concrete ``AgentRuntime`` backed by ``pi --mode rpc``.

    Returns ``PiResult`` (an ``AgentResult``) and raises ``PiError``/``PiTimeout``
    (``AgentError``/``AgentTimeout`` subclasses), so flows depend only on the
    agent ports, never on pi.
    """

    def __init__(
        self,
        *,
        pi_bin: str = "pi",
        session_dir: str = "",
        max_concurrent_sessions: int = 4,
        max_sessions_per_agent: int = 0,
        idle_ttl: float = 1800.0,
        acquire_timeout: float = 120.0,
        evict_idle_on_pressure: bool = True,
        cancel_grace: float = 10.0,
        session_proofs: SessionProofs | None = None,
        extra_env: dict[str, str] | None = None,
        inherit: tuple[str, ...] = (),
        extra_extensions: list[str] | None = None,
        session_factory: SessionFactory | None = None,
        ui_bridge: UiBridge | None = None,
        hosts: HostRouter | None = None,
        scopes: ProcessScopes | None = None,
        pool: SessionPool[PiRpcSession] | None = None,
        mechanism: Mechanism | None = None,
    ) -> None:
        self._session_dir = session_dir
        self._project_instructions = ProjectInstructions()
        # Surfaces a pi mid-turn interactive request (confirm/select) to a human;
        # injected into every stateful session so blocking UI dialogs round-trip
        # through Mattermost instead of being auto-rejected.
        self._ui_bridge = ui_bridge
        # Forwarded into every pi subprocess. .env is read by pydantic only, so
        # pi children would not otherwise see it.
        self._extra_env = extra_env or {}
        # Engine environment names every agent's process inherits, on top of
        # what its own profile names.
        self._inherit = tuple(inherit)
        # Where the application says each process's paths are; None = every
        # process unconfined.
        self._scopes = scopes
        if scopes is None and session_factory is None and landlock_abi():
            # The kernel could confine every process and nobody asked it to (a
            # session_factory starts none, so it has nothing to confine) —
            # an application that left `scopes` out would otherwise never
            # learn that its agents can read each other's conversations.
            logger.warning(
                "runtime processes run unconfined although this kernel has Landlock: "
                "pass scopes= (crucible.process_scopes.AgentProcessScopes) to confine them"
            )
        # Loaded via `-e` on every spawn. Provider extensions must load early
        # (before project trust), so they go here rather than in profile settings.
        self._extra_extensions = extra_extensions or []
        # Where each agent's processes run. The default host is a child process
        # of this one, so a deployment that has moved nobody behaves exactly as
        # it always did.
        # ``mechanism`` is what holds a process that host starts to its scope;
        # a router given here was built with its own.
        self._hosts = hosts or HostRouter(LocalHost(program=pi_bin, mechanism=mechanism))
        # Issues each process a secret for its own session, so a tool call can
        # prove which conversation it belongs to and not merely say so.
        self._proofs = session_proofs
        self._factory = session_factory or self._spawn_session
        # The pool of live sessions: the driver's own with the bounds given,
        # or one the application shares between its runtime drivers, whose
        # bounds — and reaper, and closing — are then the application's.
        self._owns_pool = pool is None
        self._pool: SessionPool[PiRpcSession] = pool if pool is not None else SessionPool(
            capacity=max_concurrent_sessions,
            per_agent=max_sessions_per_agent,
            idle_ttl=idle_ttl,
            acquire_timeout=acquire_timeout,
            evict_idle_on_pressure=evict_idle_on_pressure,
            cancel_grace=cancel_grace,
            proofs=session_proofs,
            scopes=scopes,
        )

    # -- public API (RuntimeControl) ----------------------------------------

    async def has_memory(self, agent: str, session_id: str) -> bool:
        """A live session, or memory on disk under the id the process was given.

        True as well when the memory is not this process's to read — the
        runtime's own default directory, an agent hosted elsewhere whose
        sessions live in its container. "Cannot see it" is not "forgot it": a
        caller that treats False as a conversation to start over must hear it
        only when the runtime knows, or it replays the history into a session
        that already has it, on every turn.
        """
        if self._pool.holds(safe_session_id(session_id)):
            return True
        if not self._session_dir or agent in self._hosts.remote_agents:
            return True
        return bool(self._files_of(agent, session_id))

    async def reset(self, agent: str, session_id: str) -> None:
        """End the process (its slot is free at once) and delete the memory. A
        turn in flight is cancelled first; the conversation's lock then
        serialises this with any turn about to start, so the next one finds
        nothing and begins afresh. An agent whose host keeps its memory (a
        container of its own) has the host forget it as well —
        ``PiHostError`` when the host does not answer, the memory there kept."""
        session_id = safe_session_id(session_id)
        await self.cancel(session_id)
        async with self._pool.lock(session_id):
            await self._pool.drop(session_id)
            removed = 0
            if self._session_dir:
                removed = forget_conversation_memory(Path(self._session_dir), agent, session_id)
            keeping = self._hosts.host_keeping_memory(agent)
            if keeping is not None:
                removed += await keeping.forget(agent, session_id)
        logger.info("reset session %s (%d memory file(s) removed)", session_id, removed)

    async def drop_session(self, agent: str, session_id: str) -> bool:
        """End the conversation's live process, keeping its memory (``RuntimeControl``)."""
        return await self._pool.drop_live(safe_session_id(session_id))

    async def join_turn(self, session_id: str, text: str) -> bool:
        """Put ``text`` to the turn running on this conversation (``RuntimeControl``)
        — pi's steer: False when no session is busy here."""
        return await self._pool.join(safe_session_id(session_id), text)

    async def cancel(self, session_id: str) -> bool:
        """Interrupt the turn running on this conversation, keeping the session
        for the next one (``RuntimeControl``)."""
        return await self._pool.cancel(safe_session_id(session_id))

    def passes_commands(self, profile: AgentProfile) -> bool:
        """Never: pi's own commands are not a client's to run, and a person's
        message always reaches the model."""
        return False

    async def set_mode(self, agent: str, session_id: str, mode: str) -> SessionModes:
        raise ModeRefused(MODE_REFUSED_OFF, f"agent {agent}: this runtime has no session modes")

    def stats(self) -> RuntimeStats:
        return self._pool.stats()

    def _files_of(self, agent: str, session_id: str) -> list[Path]:
        return session_files(Path(self._session_dir), agent, safe_session_id(session_id))

    async def memory_updated_at(self, agent: str, session_id: str) -> datetime | None:
        """The newest write to the conversation's memory on this disk — the
        session file's own time, no bookkeeping of ours. None for memory not
        here to read (a remote agent, the runtime's own directory, none yet)."""
        if not self._session_dir or agent in self._hosts.remote_agents:
            return None
        files = self._files_of(agent, session_id)
        if not files:
            return None
        newest = max(path.stat().st_mtime for path in files)
        return datetime.fromtimestamp(newest, tz=timezone.utc)

    # -- public API (TurnClock) ---------------------------------------------

    def human_wait(self, session_id: str) -> AbstractAsyncContextManager[None]:
        return self._pool.human_wait(safe_session_id(session_id))

    # -- public API (AgentRuntime) -------------------------------------------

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
    ) -> PiResult:
        # ``as_command`` is never asked of this driver (``passes_commands``
        # is False): every message reaches the model.
        pi_profile = require_pi_profile(profile)
        # One spelling of the key everywhere: what the process is told, what the
        # tool server sees in a call, and what cancel()/human_wait() are given.
        session_id = safe_session_id(session_id)
        if cwd and pi_profile.project_instructions:
            pi_profile = dataclasses.replace(pi_profile, append_system_prompt=await self._project_instructions.added_to(
                pi_profile.append_system_prompt, agent=pi_profile.name, folder=cwd,
            ))

        async def turn(session: PiRpcSession) -> PiResult:
            # Every turn uses `prompt` — the pi session keeps the running
            # conversation. (pi's `follow_up` only queues a message while
            # the agent is running; sent to an idle agent it never starts a
            # turn and hangs until timeout.)
            return await session.prompt(
                message, limits=_limits(pi_profile), images=images, on_event=on_event, deltas=deltas,
            )

        result = await self._pool.run(
            pi_profile.name, session_id,
            fingerprint=spawn_fingerprint(pi_profile), cwd=cwd,
            start=lambda: self._factory(pi_profile, session_id, cwd), turn=turn,
        )
        logger.info(
            "pi turn: session=%s profile=%s %.1fs tools=%d text=%d chars stop=%s model=%s",
            session_id,
            pi_profile.name,
            result.duration_s,
            len(result.tool_calls),
            len(result.text),
            result.stop_reason,
            result.model or "-",
        )
        return result

    async def run_stateless(
        self,
        profile: AgentProfile,
        message: str,
        *,
        on_event: EventCallback | None = None,
        images: Sequence[PromptImage] = (),
    ) -> PiResult:
        pi_profile = require_pi_profile(profile)
        return await self._pool.run_once(
            pi_profile.name,
            start=lambda: self._factory(pi_profile, None, None),
            turn=lambda session: session.prompt(
                message, limits=_limits(pi_profile), images=images, on_event=on_event,
            ),
        )

    def start(self) -> None:
        """AgentRuntime lifecycle: begin background maintenance (the reaper) —
        of the driver's own pool; a shared one is the application's to start."""
        if self._owns_pool:
            self.start_reaper()

    def start_reaper(self, interval: float = 60.0) -> None:
        self._pool.start_reaper(interval)

    async def close(self) -> None:
        if self._owns_pool:
            await self._pool.close()
        await self._hosts.aclose()

    async def drop_agent_sessions(self, agent: str) -> int:
        """Drop an agent's idle sessions so its next turn respawns pi with fresh
        config (new CLI flags + reloaded .pi/*). Used by hot-reload: pi bakes
        config at spawn, so a live process keeps the old config until it dies.
        A changed PROFILE restarts a process on its next turn anyway
        (``spawn_fingerprint``); this is for what the profile does not carry —
        the system prompt file, the settings, the skills' contents. On-disk pi
        memory survives a drop, so the respawn resumes the same conversation.
        Returns how many sessions were dropped.
        """
        return await self._pool.drop_idle(agent)

    # -- internals ----------------------------------------------------------

    async def _spawn_session(
        self,
        profile: PiProfile,
        session_id: str | None,
        cwd: str | None = None,
    ) -> PiRpcSession:
        # Shared env, then this agent's per-profile env (tool token), then this
        # session's id — so a tool call can be tied back to its conversation.
        # What the host's OWN environment holds is the host's business; this is
        # only what the engine grants.
        safe_id = safe_session_id(session_id) if session_id else None
        env = {**_ALWAYS_GRANTED, **self._extra_env, **profile.env}
        # Every process proves itself to the tool server, a memoryless run under
        # an id of its own that no conversation resolves to: the server can then
        # refuse a call that names no session at all, which is what a shell
        # calling it by hand would make.
        proof_id = safe_id or safe_session_id(f"{profile.name}--oneshot-{secrets.token_hex(6)}")
        env["RUNTIME_SESSION_ID"] = proof_id
        if self._proofs is not None:
            env[SESSION_PROOF_ENV] = self._proofs.issue(proof_id)
        extensions = list(self._extra_extensions)
        chain = _fallback_chain(profile)
        if chain:
            env[FALLBACK_MODELS_ENV] = ",".join(chain)
            if profile.fallback_on:
                env[FALLBACK_ON_ENV] = json.dumps(list(profile.fallback_on), ensure_ascii=False)
            extensions.append(str(FALLBACK_EXTENSION_PATH))
        if profile.loop_guard:
            env[LOOP_GUARD_ENV] = json.dumps(profile.loop_guard, separators=(",", ":"))
            extensions.append(str(LOOP_GUARD_EXTENSION_PATH))
        if MODEL_PROXY_ENV in env:
            extensions.append(str(MODEL_PROXY_EXTENSION_PATH))
        to_confirm = [name for name in profile.builtins_to_confirm if name in profile.tools]
        if to_confirm:
            env[CONFIRM_ENV] = ",".join(to_confirm)
        scope = await self._scopes.scope_for(profile.name, safe_id, cwd=cwd) if self._scopes else None
        request = SpawnRequest(
            agent=profile.name,
            profile_dir=profile.config_dir,
            session_id=safe_id,
            tools=profile.tools,
            skills=profile.skills,
            provider=profile.provider,
            model=profile.model,
            thinking=profile.thinking,
            system_prompt_mode=profile.system_prompt_mode,
            append_system_prompt=_appended_system_prompt(profile),
            env=env,
            inherit=(*self._inherit, *profile.inherit),
            inherit_all=profile.inherit_all,
            env_files={name: Path(value) for name, value in profile.env_files.items()},
            session_dir=Path(self._session_dir) if self._session_dir else None,
            extensions=tuple(extensions),
            cwd=Path(cwd) if cwd else None,
            process_scope=scope,
        )
        try:
            transport = await self._hosts.for_agent(profile.name).open(request)
        except BaseException:
            if self._scopes is not None and scope is not None:
                self._scopes.release(profile.name, scope)  # never started
            raise
        # The coerced id, not the one the caller passed: it is what the tool
        # extension reports and what the store keys on, so the UI bridge must
        # resolve the same conversation from it.
        return PiRpcSession(
            transport,
            ui_bridge=self._ui_bridge,
            session_id=safe_id or "",
            proof_session_id=proof_id,
            process_scope=scope,
        )
