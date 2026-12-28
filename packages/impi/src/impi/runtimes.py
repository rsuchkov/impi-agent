"""The runtimes impi runs its agents on, built here and nowhere else.

The one module of the application that knows a runtime by name: which driver
stands behind each word an agent's ``runtime.kind`` may use, what a process is
started with, where the agents' processes run, who captions a runtime's
built-in tools and who keeps its login fresh. ``app.py`` composes the engine
over the ``AgentRuntime`` port and asks here for the concrete pieces.

Four drivers today — pi, Claude Code and Codex through their ACP adapters,
and Antigravity, which speaks ACP itself — behind one ``RuntimeRouter``: a turn goes to the driver whose
profile it carries, a question about an agent's conversations to the driver
its profile names, and every driver keeps its live sessions in one
``SessionPool``, so the
deployment's bounds (``RUNTIME_MAX_*``) are bounds on the machine, not on
each runtime apart. ``ProfileBuilder`` maps a spec onto the profile of the
runtime it names; a spec asking for what its runtime has not is refused there,
with the reason, and the agent is not started.
"""

import dataclasses
import logging
import os
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from crucible.config import (
    RUNTIME_ANTIGRAVITY,
    RUNTIME_CLAUDE,
    RUNTIME_CODEX,
    RUNTIME_PI,
)
from crucible.confinement import Mechanism
from crucible.gateways import GatewayConfig
from crucible.ports.agent import AgentProfile, AgentSpec
from crucible.ports.agent.confinement import ProcessScopes
from crucible.ports.agent.confirmation import BuiltinConfirmation
from crucible.ports.agent.runtime import (
    NO_DELTAS,
    AgentResult,
    AgentRuntime,
    Deltas,
    EventCallback,
    PromptImage,
    RuntimeControl,
    RuntimeStats,
    SessionProofs,
    TurnClock,
)
from crucible.ports.agent.session_control import SessionModes
from crucible.ports.agent.session_notes import SessionNotes
from crucible.ports.agent.spec import SYSTEM_PROMPT_APPEND
from crucible.ports.agent.ui import UiBridge
from crucible.ports.entitlement import ModelNotAllowed
from crucible.runtimes.acp import (
    AcpProfile,
    AcpRuntime,
    Adapter,
    AntigravityAdapter,
    ClaudeAdapter,
    CodexAdapter,
    build_acp_profile,
    narrow_acp_profile,
)
from crucible.runtimes.acp.adapters import antigravity, claude, codex
from crucible.runtimes.common.homes import runtime_home
from crucible.runtimes.common.memory import forget_conversation_memory, safe_session_id
from crucible.runtimes.common.packages import installed_package_version
from crucible.runtimes.common.pool import SessionPool
from crucible.runtimes.pi import (
    EXTENSION_PATH,
    HostRouter,
    LocalHost,
    PiProfile,
    RemoteHost,
    build_pi_profile,
    narrow_pi_profile,
    with_tool_env,
)
from crucible.runtimes.pi.auth_file import configured_providers, runtime_agent_dir
from crucible.runtimes.pi.auth_refresh import AuthRefresher
from crucible.runtimes.pi.captions import PiBuiltinCaptions
from crucible.runtimes.pi.runtime import PiRuntime
from crucible.runtimes.pi.settings import request_idle_timeout_s
from crucible.runtimes.pi.storage import prepare_runtime_agent_dir
from crucible.session_retention import ForgetMemory
from crucible.sessions_cli import KeptElsewhere
from crucible.tools.wiring import ToolWiring, without_door
from impi import __version__
from impi.config import ImpiSettings
from impi.deployment_report import agents_dir_extensions, fallback_report
from impi.profiles import build_model_env
from impi.provisioning import ProfileScaffold, agent_env_key

logger = logging.getLogger(__name__)

@dataclasses.dataclass(frozen=True)
class AcpAdapterEntry:
    """A runtime on an ACP adapter: the adapter, and the setting that names
    the program it starts (``CLAUDE_ACP_BIN``, ``CODEX_ACP_BIN``,
    ``ANTIGRAVITY_BIN``), and how its version is read."""

    make: Callable[..., Adapter]
    program_of: Callable[[ImpiSettings], str]
    version_of: Callable[[str], str] = installed_package_version


# The runtimes that run on an ACP adapter, by their word. A profile is built
# for the adapter with its default program — its word, its provider and what
# it refuses do not depend on which binary runs it; a process is started with
# the one the settings name (``acp_adapter``).
ACP_ADAPTERS: Mapping[str, AcpAdapterEntry] = {
    RUNTIME_CLAUDE: AcpAdapterEntry(ClaudeAdapter, lambda settings: settings.claude_acp_bin),
    RUNTIME_CODEX: AcpAdapterEntry(CodexAdapter, lambda settings: settings.codex_acp_bin),
    RUNTIME_ANTIGRAVITY: AcpAdapterEntry(
        AntigravityAdapter, lambda settings: settings.antigravity_bin, antigravity.program_version,
    ),
}
# The word of the runtime whose adapter a profile names (``AcpProfile.adapter``).
_RUNTIME_BY_ADAPTER = {entry.make().kind: word for word, entry in ACP_ADAPTERS.items()}


def acp_adapter(settings: ImpiSettings, kind: str) -> Adapter:
    """The adapter of the runtime ``kind`` names, starting the program the
    settings name for it."""
    entry = ACP_ADAPTERS[kind]
    return entry.make(program=entry.program_of(settings))


def profile_scaffold(kind: str) -> ProfileScaffold:
    """What a fresh profile on the runtime ``kind`` names starts with. Codex
    reads no file without its shell, which the engine keeps off, and takes
    SYSTEM.md after its own prompt only; Antigravity reads files without its
    shell, which the engine keeps off as well. Every other runtime starts with
    the scaffold's own."""
    if kind == RUNTIME_CODEX:
        return ProfileScaffold(tools=("write",), system_prompt_mode=SYSTEM_PROMPT_APPEND)
    if kind == RUNTIME_ANTIGRAVITY:
        return ProfileScaffold(tools=("read", "write"))
    return ProfileScaffold()


class RuntimeDriver(AgentRuntime, RuntimeControl, TurnClock, Protocol):
    """What every driver behind the router is: the three runtime ports in one."""


class ProfileBuilder:
    """Maps a spec onto the profile of the runtime it names — the driver's own
    mapping, the agent's gateway formatting hint, and its env: the tools' (a
    token and a manifest for the HTTP door, when the runtime calls it; the
    directories and keys the engine hands it either way) and its own model
    endpoint. The sole place profiles are built — at boot and, as the
    reloader's ``build_profile``, on every hot-reload (re-reading live
    hints/caps/env). A spec asking for what its runtime has not raises
    ``ValueError`` with the reasons; the caller leaves the agent unstarted.
    """

    def __init__(
        self, tools: ToolWiring, *, engine_owned: frozenset[str] = frozenset(),
        model_env_for: Callable[[str], Mapping[str, str]] = lambda _agent: {},
        default_runtime: str = RUNTIME_PI,
        in_container: Callable[[str], bool] = lambda _agent: False,
    ) -> None:
        self._tools = tools
        # Whether the deployment gives an agent a container of its own — pi's
        # alone today, so an agent on another runtime with one is refused.
        self._in_container = in_container
        # The runtime for a spec that names none (one built by hand; the
        # loader resolves the word for every profile it reads).
        self._default_runtime = default_runtime
        # Agents that are part of the engine (support): their processes inherit
        # the engine's whole environment, as the CLI they run does. Everyone
        # else inherits the base set plus what their profile names.
        self._engine_owned = engine_owned
        # An agent's own model endpoint (AGENTS_LLM_*__<AGENT>): in its profile's env,
        # which is the one place a variable reaches that agent's processes and
        # no other's — the key for a model one agent answers with stays its.
        self._model_env_for = model_env_for
        self.hints: dict[str, str] = {}  # agent -> its gateway's formatting rules

    def set_hint(self, name: str, hint: str) -> None:
        self.hints[name] = hint

    def build(self, spec: AgentSpec) -> AgentProfile:
        env = self._tools.profile_env(spec)
        own_model = self._model_env_for(spec.name)
        if own_model:
            env = {**(env or {}), **own_model}
        hint = self.hints.get(spec.name, "")
        engine_owned = spec.name in self._engine_owned
        kind = spec.runtime or self._default_runtime
        if kind in ACP_ADAPTERS:
            if self._in_container(spec.name):
                raise ValueError(
                    f"it runs on {kind}, which cannot run in a container of its own yet — "
                    f"take its AGENTS_HOST_TOKEN__* away or set runtime.kind: {RUNTIME_PI}"
                )
            # The engine's tools reach an agent on an ACP adapter as an MCP
            # server its session is told about, not through its environment:
            # the door goes on the profile, and its variables stay out of the
            # process.
            base = build_acp_profile(spec, adapter=ACP_ADAPTERS[kind].make())
            return dataclasses.replace(
                base, append_system_prompt=hint, inherit_all=engine_owned, env=without_door(env) or {},
                tool_door=self._tools.door(spec.name),
            )
        base = build_pi_profile(spec)
        # The runtime tells every agent how its prompt is framed; what is
        # added here is its gateway's formatting rules.
        base = dataclasses.replace(base, append_system_prompt=hint, inherit_all=engine_owned)
        return with_tool_env(base, env)


class RuntimeRouter:
    """The engine's runtime: ``AgentRuntime``, ``RuntimeControl`` and
    ``TurnClock`` over the drivers, one per word in ``RUNTIME_KINDS``.

    A turn runs on the driver whose profile it carries (``PiProfile``,
    ``AcpProfile``). A question about an agent — its conversations' memory, a
    reset, a reload's drop — goes to the driver the agent's profile names now
    (``runtime_of``; an agent nobody knows is the default's). A question about a
    live turn — cancel, join, the clock paused for a person, how full the
    machine is — is the shared pool's, which any driver answers alike. A
    session's mode is the agent's driver's to set, and whether a command
    passes is the profile's driver's to say.

    A reset forgets the conversation's session note (``session_notes``) as
    well, whichever driver did the reset: a note a driver wrote while the
    agent ran on it outlives a move to a driver that keeps none, and a move
    back would resume the session the reset was to forget.
    """

    def __init__(
        self,
        drivers: Mapping[str, RuntimeDriver],
        *,
        pool: SessionPool[Any],
        default: str,
        runtime_of: Callable[[str], str | None],
        session_notes: SessionNotes | None = None,
    ) -> None:
        if default not in drivers:
            raise ValueError(f"the default runtime {default!r} has no driver among {', '.join(drivers)}")
        self._drivers = dict(drivers)
        self._pool = pool
        self._default = drivers[default]
        self._runtime_of = runtime_of
        self._session_notes = session_notes

    # -- which driver ------------------------------------------------------------------

    def driver_for(self, agent: str) -> RuntimeDriver:
        """The driver an agent runs on now, by its profile's word."""
        kind = self._runtime_of(agent)
        return self._drivers.get(kind or "", self._default)

    @staticmethod
    def runtime_of_profile(profile: AgentProfile) -> str:
        if isinstance(profile, AcpProfile):
            return _RUNTIME_BY_ADAPTER[profile.adapter]
        if isinstance(profile, PiProfile):
            return RUNTIME_PI
        raise TypeError(f"no runtime driver runs a {type(profile).__name__}")

    def _by_profile(self, profile: AgentProfile) -> RuntimeDriver:
        return self._drivers[self.runtime_of_profile(profile)]

    def narrow(
        self,
        profile: AgentProfile,
        *,
        tools: Collection[str] | None,
        instructions: str,
        env: Mapping[str, str] | None,
        deferred: Collection[str] | None = None,
        model: str | None = None,
        fallback_models: Collection[str] | None = None,
    ) -> AgentProfile:
        """The ``ProfileNarrowing`` for every driver: the agent's profile as one
        conversation's process gets it, by the driver whose profile it is. An
        ACP process is handed the tool server as its door, so none of the door
        variables go into its environment; what the ACP driver cannot run is
        the port's ``ModelNotAllowed``."""
        if isinstance(profile, AcpProfile):
            try:
                return narrow_acp_profile(
                    profile, tools=tools, instructions=instructions, env=without_door(env), deferred=deferred,
                    model=model, fallback_models=fallback_models,
                )
            except ValueError as exc:
                raise ModelNotAllowed(profile.name, model or "", str(exc)) from exc
        return narrow_pi_profile(
            profile, tools=tools, instructions=instructions, env=env, deferred=deferred,
            model=model, fallback_models=fallback_models,
        )

    # -- AgentRuntime ------------------------------------------------------------------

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
    ) -> AgentResult:
        return await self._by_profile(profile).run_stateful(
            profile, session_id, message, on_event=on_event, cwd=cwd, images=images, deltas=deltas,
            as_command=as_command,
        )

    async def run_stateless(
        self,
        profile: AgentProfile,
        message: str,
        *,
        on_event: EventCallback | None = None,
        images: Sequence[PromptImage] = (),
    ) -> AgentResult:
        return await self._by_profile(profile).run_stateless(profile, message, on_event=on_event, images=images)

    def start(self) -> None:
        """The shared pool's reaper, then whatever each driver starts of its own."""
        self._pool.start_reaper()
        for driver in self._drivers.values():
            driver.start()

    async def close(self) -> None:
        for driver in self._drivers.values():
            await driver.close()
        await self._pool.close()

    async def drop_agent_sessions(self, agent: str) -> int:
        return await self.driver_for(agent).drop_agent_sessions(agent)

    # -- RuntimeControl -----------------------------------------------------------------

    async def has_memory(self, agent: str, session_id: str) -> bool:
        return await self.driver_for(agent).has_memory(agent, session_id)

    async def memory_updated_at(self, agent: str, session_id: str) -> datetime | None:
        return await self.driver_for(agent).memory_updated_at(agent, session_id)

    async def reset(self, agent: str, session_id: str) -> None:
        await self.driver_for(agent).reset(agent, session_id)
        if self._session_notes is not None:
            await self._session_notes.forget_session_note(agent, safe_session_id(session_id))

    async def drop_session(self, agent: str, session_id: str) -> bool:
        return await self.driver_for(agent).drop_session(agent, session_id)

    async def cancel(self, session_id: str) -> bool:
        # The pool's, whichever driver's session it is.
        return await self._default.cancel(session_id)

    async def join_turn(self, session_id: str, text: str) -> bool:
        return await self._default.join_turn(session_id, text)

    def passes_commands(self, profile: AgentProfile) -> bool:
        return self._by_profile(profile).passes_commands(profile)

    async def set_mode(self, agent: str, session_id: str, mode: str) -> SessionModes:
        return await self.driver_for(agent).set_mode(agent, session_id, mode)

    def stats(self) -> RuntimeStats:
        return self._pool.stats()

    # -- TurnClock --------------------------------------------------------------------------

    def human_wait(self, session_id: str) -> AbstractAsyncContextManager[None]:
        return self._default.human_wait(session_id)


def build_session_pool(settings: ImpiSettings, *, session_proofs: SessionProofs, scopes: ProcessScopes) -> SessionPool[Any]:
    """The one pool of live sessions every driver puts its own into, with the
    deployment's bounds. Typed loosely on purpose: it holds the sessions of
    several drivers, each reading its own back by the conversation's key."""
    return SessionPool(
        capacity=settings.runtime_max_concurrent_sessions,
        per_agent=settings.runtime_max_sessions_per_agent,
        idle_ttl=settings.runtime_session_idle_ttl,
        acquire_timeout=settings.runtime_acquire_timeout_s,
        evict_idle_on_pressure=settings.runtime_evict_idle_on_pressure,
        proofs=session_proofs,
        scopes=scopes,
    )


def build_runtime(
    settings: ImpiSettings,
    *,
    session_proofs: SessionProofs,
    session_notes: SessionNotes,
    ui_bridge: UiBridge | None,
    builtin_confirmation: BuiltinConfirmation | None,
    hosts: HostRouter,
    scopes: ProcessScopes,
    mechanism: Mechanism | None = None,
    runtime_of: Callable[[str], str | None],
    profile_of: Callable[[str], AgentProfile | None],
) -> RuntimeRouter:
    """The runtime every agent runs on: every driver over one pool, behind the
    router, both proving their processes' sessions to the tool server with
    ``session_proofs``; the drivers that resume a session by an id of the
    runtime's note it, and a client's mode, in ``session_notes`` (the
    store). A built-in call a profile asks about is asked about
    through ``builtin_confirmation`` by the drivers that ask the engine
    themselves; the tool bridge asks through the tool server."""
    pool = build_session_pool(settings, session_proofs=session_proofs, scopes=scopes)
    pi = PiRuntime(
        pi_bin=settings.pi_bin,
        session_dir=str(settings.resolved_session_dir),
        session_proofs=session_proofs,
        extra_env=build_model_env(settings),
        inherit=settings.runtime_env_names(),
        extra_extensions=build_pi_extensions(settings),
        ui_bridge=ui_bridge,
        hosts=hosts,
        scopes=scopes,
        pool=pool,
    )
    drivers: dict[str, RuntimeDriver] = {RUNTIME_PI: pi}
    for kind in ACP_ADAPTERS:
        drivers[kind] = AcpRuntime(
            acp_adapter(settings, kind),
            session_dir=str(settings.resolved_session_dir),
            homes_dir=str(settings.resolved_homes_dir),
            session_proofs=session_proofs,
            session_notes=session_notes,
            extra_env=build_model_env(settings),
            inherit=settings.runtime_env_names(),
            scopes=scopes,
            mechanism=mechanism,
            version=__version__,
            pool=pool,
            profile_of=profile_of,
            ui_bridge=ui_bridge,
            builtin_confirmation=builtin_confirmation,
        )
    return RuntimeRouter(
        drivers, pool=pool, default=settings.default_runtime, runtime_of=runtime_of, session_notes=session_notes,
    )


def _own_host(settings: ImpiSettings, agent: str) -> RemoteHost | None:
    """The agent's container's host, where its pi keeps its memory; None for
    an agent that runs in the engine."""
    url, token = settings.agent_host_for(agent)
    if not url:
        return None
    return RemoteHost(url=url, token=token, connect_timeout=settings.agent_host_timeout)


def kept_elsewhere_lookup(settings: ImpiSettings) -> KeptElsewhere:
    """What the sessions CLI is told is remembered out of its reach: an agent
    in a container of its own keeps its conversations' memory there, and its
    host says which (``PiHostError`` when it does not answer)."""

    async def kept_elsewhere(agent: str) -> frozenset[str] | None:
        host = _own_host(settings, agent)
        if host is None:
            return None
        try:
            return await host.kept_sessions(agent)
        finally:
            await host.aclose()

    return kept_elsewhere


def memory_forgetter(
    settings: ImpiSettings, *, spec_of: Callable[[str], AgentSpec | None], session_notes: SessionNotes,
) -> ForgetMemory:
    """How a conversation's memory is forgotten outside a running engine — the
    sessions CLI: a pi conversation is files under the session directory, and
    in the agent's container when it has one of its own (its host is asked,
    ``PiHostError`` when it does not answer); one on an ACP adapter is a
    session the adapter is asked to delete, from a short-lived process in the
    agent's home, found by the note in ``session_notes`` (the store), which
    goes with it. ``spec_of`` reads an agent's profile as the engine would (None for
    one it cannot read); which runtime that names, and what its profile is on
    it, is this module's to know. An agent with no profile has no container
    to ask, as in the engine: its conversations are forgotten as files here,
    whatever token is left in the settings."""
    runtime_of = runtime_lookup(spec_of)

    def profile_of(agent: str) -> AgentProfile | None:
        spec = spec_of(agent)
        if spec is None or spec.runtime not in ACP_ADAPTERS:
            return None
        return build_acp_profile(spec, adapter=ACP_ADAPTERS[spec.runtime].make())

    on_adapters = {
        kind: AcpRuntime(
            acp_adapter(settings, kind),
            session_dir=str(settings.resolved_session_dir),
            homes_dir=str(settings.resolved_homes_dir),
            session_notes=session_notes,
            extra_env=build_model_env(settings),
            inherit=settings.runtime_env_names(),
            version=__version__,
            profile_of=profile_of,
        )
        for kind in ACP_ADAPTERS
    }

    async def forget(agent: str, runtime_session_id: str) -> None:
        driver = on_adapters.get(runtime_of(agent) or "")
        if driver is not None:
            await driver.reset(agent, runtime_session_id)
            return
        # What the engine kept before the agent moved to a container of its
        # own goes too, and a note an adapter's driver wrote before the agent
        # moved off it.
        forget_conversation_memory(settings.resolved_session_dir, agent, runtime_session_id)
        await session_notes.forget_session_note(agent, runtime_session_id)
        host = _own_host(settings, agent) if spec_of(agent) is not None else None
        if host is None:
            return
        try:
            await host.forget(agent, runtime_session_id)
        finally:
            await host.aclose()

    return forget


def tools_the_runtime_lacks(kind: str) -> frozenset[str]:
    """The tool words the runtime ``kind`` has no tool for — a profile on it
    naming one is refused, so nothing should ask a person to add one."""
    return _TOOLS_LACKED.get(kind, frozenset())


_TOOLS_LACKED: Mapping[str, frozenset[str]] = {
    RUNTIME_CODEX: frozenset(codex.NO_TOOL_FOR),
    RUNTIME_ANTIGRAVITY: frozenset(antigravity.NO_TOOL_FOR),
}


def runtime_lookup(
    spec_of: Callable[[str], AgentSpec | None],
    profile_of: Callable[[str], AgentProfile | None] = lambda _agent: None,
) -> Callable[[str], str | None]:
    """An agent's runtime word: the runtime of the profile it runs on now
    (``profile_of``), else its spec's as read live. A running agent's own
    profile decides — a reload that could not build the new one keeps the
    agent on the old, while the spec already names another runtime."""
    def runtime_of(agent: str) -> str | None:
        running = profile_of(agent)
        if running is not None:
            return RuntimeRouter.runtime_of_profile(running)
        spec = spec_of(agent)
        return spec.runtime if spec is not None else None

    return runtime_of


def build_pi_extensions(settings: ImpiSettings) -> list[str]:
    """pi extensions loaded via -e on every spawn.

    The engine's own tool bridge ships with the pi driver and is always loaded
    first; any extra extensions in the agents directory
    (``_extensions/*/index.ts``) are appended, so the agents directory can add its
    own without touching the engine.
    """
    paths = [str(EXTENSION_PATH.resolve())]
    if not settings.agents_path:
        return paths
    ext_root = Path(settings.agents_path) / "_extensions"
    present, enabled = agents_dir_extensions(ext_root, settings.runtime_extension_names())
    for name in present:
        if name not in enabled:
            logger.warning(
                "extension %s is present in %s but not enabled — name it in "
                "RUNTIME_EXTENSIONS to load it into every agent", name, ext_root,
            )
    for name in settings.runtime_extension_names():
        if name not in present:
            logger.warning(
                "RUNTIME_EXTENSIONS names %s, but %s/%s/index.ts does not exist", name, ext_root, name,
            )
    paths += [str((ext_root / name / "index.ts").resolve()) for name in enabled]
    return paths


def build_agent_hosts(
    settings: ImpiSettings,
    specs: Sequence[AgentSpec],
    files_dir_for: Callable[[str], Path] | None = None,
    *,
    mechanism: Mechanism | None = None,
) -> HostRouter:
    """Where each agent's runtime runs, and what holds a process the engine
    itself starts to its scope (``mechanism``; a container's own host holds
    its processes with Landlock).

    The default is a child process of this one — what a deployment that has not
    turned the axis on keeps doing, and what the engine falls back to for any
    agent whose own host is not configured yet. An agent gets a host of its own
    the moment there is a token for it, which is what `agent sync` writes when
    it creates the container. A container of its own is pi's today: an agent
    on another runtime is given no host here, and ``ProfileBuilder`` refuses
    to start it (``in_container``) rather than run it in the engine as if it
    had none — the other agents start all the same.
    """
    router = HostRouter(LocalHost(program=settings.pi_bin, mechanism=mechanism))
    if not settings.agent_hosts_enabled:
        return router
    library = settings.resolved_skills_path
    for spec in specs:
        if spec.runtime and spec.runtime != RUNTIME_PI:
            continue  # in the engine's process, which sync and the start-up report say
        url, token = settings.agent_host_for(spec.name)
        if not url:
            logger.warning(
                "agent %s has no container of its own yet — it runs in the engine "
                "(run `impi agent sync` to give it one)",
                spec.name,
            )
            continue
        router.add(
            spec.name,
            RemoteHost(
                url=url,
                token=token,
                library_root=library if library.is_dir() else None,
                files_root=files_dir_for(spec.name) if files_dir_for else None,
                shared_root=settings.resolved_shared_dirs_root if spec.shared_dirs else None,
                connect_timeout=settings.agent_host_timeout,
            ),
        )
    if router.remote_agents:
        logger.info(
            "Agents running in containers of their own: %s",
            ", ".join(router.remote_agents),
        )
    return router


def fallback_lines(
    specs: Sequence[AgentSpec], defaults: Mapping[str, GatewayConfig | None], *, in_container: Callable[[str], bool],
) -> tuple[str | None, list[str]]:
    """The startup report's lines on fallback models: which agents move on to
    which, and the warnings — a fallback whose provider the agent's runtime has
    no login for, an idle timeout past the runtime's own request timeout. An
    agent in its own container (``in_container``) is handed the credential
    file alone. Only pi agents have fallbacks (another runtime refuses the
    setting), so nothing here is said of the others."""
    here, own_container = configured_providers(), configured_providers(definitions=False)
    return fallback_report(
        specs, defaults,
        providers_for=lambda name: own_container if in_container(name) else here,
        request_timeout_for=lambda spec: request_idle_timeout_s(spec.profile_dir),
    )


def _agents_on_adapter(
    settings: ImpiSettings, specs: Sequence[AgentSpec], kind: str, setting: str,
) -> tuple[list[AgentSpec], str, list[str]]:
    """The agents that run on the ACP runtime ``kind``, the version of the
    adapter program the settings name for it (``setting``), and — that
    program not installed — the warning that those agents will not answer."""
    agents = [spec for spec in specs if (spec.runtime or settings.default_runtime) == kind]
    if not agents:
        return [], "", []
    program = ACP_ADAPTERS[kind].program_of(settings)
    version = ACP_ADAPTERS[kind].version_of(program)
    if not version:
        names = ", ".join(spec.name for spec in agents)
        return agents, "", [f"runtime {kind}: {program} is not installed, or not on PATH ({setting}) — {names} will not answer"]
    return agents, version, []


def _steering_line(kind: str) -> str:
    """What JOIN_RUNNING_TURNS comes to for the agents on an ACP runtime."""
    article = "an" if kind[0] in "aeiou" else "a"
    return (
        f"JOIN_RUNNING_TURNS: a message during {article} {kind} agent's turn joins it only where the adapter "
        "takes steering; otherwise it waits for the next turn"
    )


def claude_report(
    settings: ImpiSettings, specs: Sequence[AgentSpec], *, join_running_turns: bool,
) -> tuple[list[str], list[str]]:
    """The startup report's and ``impi health``'s lines on the agents that run
    on claude: the adapter's version and each agent's way in — a Claude
    subscription, an API key, or none yet — with what follows from each. The
    first list is said, the second warned. Nothing when no agent runs there."""
    agents, version, missing = _agents_on_adapter(settings, specs, RUNTIME_CLAUDE, "CLAUDE_ACP_BIN")
    if not agents or missing:
        return [], missing
    adapter = ClaudeAdapter(program=settings.claude_acp_bin)
    cli = claude.cli_path(settings.claude_acp_bin)
    said: list[str] = []
    warnings: list[str] = []
    on_subscription: list[str] = []
    for spec in agents:
        home = runtime_home(settings.resolved_homes_dir, spec.name, claude.KIND)
        env = {**_probe_base_env(), **adapter.environment(home, build_model_env(settings, spec.name), ())}
        status = claude.auth_status(cli, env)
        if status.error:
            warnings.append(f"{spec.name}: whether it is signed in could not be read: {status.error}")
        elif not status.logged_in:
            warnings.append(
                f"{spec.name} is not signed in — run: impi runtime login {spec.name} "
                f"(or hand it a key: LLM_API_KEY, or {agent_env_key(spec.name, 'LLM_API_KEY')})"
            )
        elif status.method == claude.AUTH_SUBSCRIPTION:
            said.append(f"{spec.name}: a Claude subscription" + (f" ({status.tier})" if status.tier else ""))
            on_subscription.append(spec.name)
        else:
            said.append(f"{spec.name}: an API key")
    lines = [f"runtime claude: {settings.claude_acp_bin} {version}" + (f"; {'; '.join(said)}" if said else "")]
    if on_subscription:
        warnings.append(
            "signed in with a personal Claude subscription, so answering as the person who signed in, "
            "under that subscription's terms rather than an API agreement, and with that person's email "
            "in the model's context for anyone the agent answers to ask (an API key carries neither): "
            + ", ".join(on_subscription)
        )
    if join_running_turns:
        lines.append(_steering_line(RUNTIME_CLAUDE))
    return lines, warnings


def codex_report(
    settings: ImpiSettings, specs: Sequence[AgentSpec], *, join_running_turns: bool,
) -> tuple[list[str], list[str]]:
    """The startup report's and ``impi health``'s lines on the agents that run
    on codex: the adapter's version and each agent's way in — a ChatGPT
    sign-in, a key it signed in with, the deployment's key, or none yet —
    with what follows from each. The first list is said, the second warned.
    Nothing when no agent runs there."""
    agents, version, missing = _agents_on_adapter(settings, specs, RUNTIME_CODEX, "CODEX_ACP_BIN")
    if not agents or missing:
        return [], missing
    cli = codex.cli_path(settings.codex_acp_bin)
    said: list[str] = []
    warnings: list[str] = []
    on_subscription: list[str] = []
    for spec in agents:
        home = runtime_home(settings.resolved_homes_dir, spec.name, codex.KIND)
        status = codex.auth_status(cli, {**_probe_base_env(), codex.HOME_ENV: str(home)})
        keyed = bool(build_model_env(settings, spec.name).get(codex.GRANTED_API_KEY))
        if status.error:
            warnings.append(f"{spec.name}: whether it is signed in could not be read: {status.error}")
        elif status.logged_in and status.method == codex.AUTH_SUBSCRIPTION:
            said.append(f"{spec.name}: a ChatGPT sign-in")
            on_subscription.append(spec.name)
            if keyed:
                warnings.append(
                    f"{spec.name} has both a ChatGPT sign-in and a key: codex uses the sign-in and never "
                    "the key — remove one of the two"
                )
        elif keyed:
            said.append(f"{spec.name}: an API key")
        elif status.logged_in:
            warnings.append(
                f"{spec.name} holds a key it signed in with earlier, but none is handed to it now: the stored "
                f"key is dropped at its next start — hand it a key (LLM_API_KEY, or "
                f"{agent_env_key(spec.name, 'LLM_API_KEY')}) or run: impi runtime login {spec.name}"
            )
        else:
            warnings.append(
                f"{spec.name} is not signed in — run: impi runtime login {spec.name} "
                f"(or hand it a key: LLM_API_KEY, or {agent_env_key(spec.name, 'LLM_API_KEY')})"
            )
    lines = [f"runtime codex: {settings.codex_acp_bin} {version}" + (f"; {'; '.join(said)}" if said else "")]
    if on_subscription:
        warnings.append(
            "signed in with a personal ChatGPT account, so answering as the person who signed in, under "
            "that account's terms rather than an API agreement (an API key carries no person): "
            + ", ".join(on_subscription)
        )
    if join_running_turns:
        lines.append(_steering_line(RUNTIME_CODEX))
    return lines, warnings


def antigravity_report(
    settings: ImpiSettings, specs: Sequence[AgentSpec], *, join_running_turns: bool,
) -> tuple[list[str], list[str]]:
    """The startup report's and ``impi health``'s lines on the agents that run
    on antigravity: the program's version and each agent's way in — a key, a
    Google sign-in, or none yet — with what follows from each. The first list
    is said, the second warned. Nothing when no agent runs there."""
    agents, version, missing = _agents_on_adapter(settings, specs, RUNTIME_ANTIGRAVITY, "ANTIGRAVITY_BIN")
    if not agents or missing:
        return [], missing
    said: list[str] = []
    warnings: list[str] = []
    on_account: list[str] = []
    for spec in agents:
        if build_model_env(settings, spec.name).get(antigravity.GRANTED_API_KEY):
            said.append(f"{spec.name}: an API key")
        elif antigravity.signed_in(runtime_home(settings.resolved_homes_dir, spec.name, antigravity.KIND)):
            said.append(f"{spec.name}: a Google sign-in")
            on_account.append(spec.name)
        else:
            warnings.append(
                f"{spec.name} is not signed in — run: impi runtime login {spec.name} "
                f"(or hand it a key: LLM_API_KEY, or {agent_env_key(spec.name, 'LLM_API_KEY')})"
            )
    lines = [f"runtime antigravity: {settings.antigravity_bin} {version}" + (f"; {'; '.join(said)}" if said else "")]
    if on_account:
        warnings.append(
            "signed in with a personal Google account, whose terms do not allow sharing it between people: fit for "
            "an agent that answers its owner alone, and an agent that answers others needs an API key: "
            + ", ".join(on_account)
        )
    if join_running_turns:
        lines.append(_steering_line(RUNTIME_ANTIGRAVITY))
    return lines, warnings


def acp_runtime_reports(
    settings: ImpiSettings, specs: Sequence[AgentSpec], *, join_running_turns: bool,
) -> tuple[list[str], list[str]]:
    """What the startup report and ``impi health`` say of the agents on every
    ACP runtime, one runtime after another: the lines said, the lines warned."""
    lines: list[str] = []
    warnings: list[str] = []
    for report in (claude_report, codex_report, antigravity_report):
        said, warned = report(settings, specs, join_running_turns=join_running_turns)
        lines += said
        warnings += warned
    return lines, warnings


def _probe_base_env() -> dict[str, str]:
    """What a short-lived CLI run needs of this process's environment: where
    programs are, and a home and a temp directory to touch nothing else."""
    return {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL") if name in os.environ}


def login_command(settings: ImpiSettings, agent: str, kind: str) -> tuple[list[str], dict[str, str], Path]:
    """How ``agent``, on the runtime ``kind`` names (claude, codex or
    antigravity), is signed in by hand: the runtime's own login — Claude
    Code's ``auth login``, Codex's ``login`` (with a code to type at OpenAI's
    page where no browser opens here), Antigravity's ``login`` (a link to open
    and a code to paste) — pointed at the agent's home so the login is this agent's
    and no other's. The argv, the environment to run it in (this process's,
    plus the home), and the home itself, for the operator to be told where
    the login went. ValueError for a runtime that signs in otherwise."""
    if kind == RUNTIME_CLAUDE:
        adapter = ClaudeAdapter(program=settings.claude_acp_bin)
        home = runtime_home(settings.resolved_homes_dir, agent, claude.KIND)
        env = {**os.environ, **adapter.environment(home, {}, ())}
        return [claude.cli_path(settings.claude_acp_bin), "auth", "login"], env, home
    if kind == RUNTIME_CODEX:
        home = runtime_home(settings.resolved_homes_dir, agent, codex.KIND)
        argv = [codex.cli_path(settings.codex_acp_bin), "login"]
        if not _browser_opens():
            argv.append(codex.DEVICE_AUTH_FLAG)
        return argv, {**os.environ, codex.HOME_ENV: str(home)}, home
    if kind == RUNTIME_ANTIGRAVITY:
        home = runtime_home(settings.resolved_homes_dir, agent, antigravity.KIND)
        # The program runs here as the operator, unconfined: not on what the
        # agent's process may have left in the home.
        AntigravityAdapter().prepare_home(home, {})
        argv, own = antigravity.sign_in_command(settings.antigravity_bin, home)
        return argv, {**os.environ, **own}, home
    raise ValueError(f"an agent on {kind} is not signed in by itself")


def _browser_opens() -> bool:
    """Whether a login run here can open a browser for the person at the
    terminal: a desktop session (or macOS). In a container, never."""
    return sys.platform == "darwin" or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def runtime_captions() -> PiBuiltinCaptions:
    """Who captions a call of pi's own built-in tools for the person watching —
    after the deployment's tools have had their say. The ACP adapter captions
    its own calls itself (the title it sends with each)."""
    return PiBuiltinCaptions()


def auth_refresher(settings: ImpiSettings) -> AuthRefresher:
    """Who keeps pi's login fresh while the engine runs. Claude Code's is the
    adapter's own to refresh, in the agent's home."""
    return AuthRefresher(program=settings.pi_bin)


def prepare_runtime_files(settings: ImpiSettings) -> None:
    """The runtimes' own files, created before the first process starts: pi's
    agent directory a confined process may only read, and the root of the
    agents' homes."""
    prepare_runtime_agent_dir(runtime_agent_dir())
    settings.resolved_homes_dir.mkdir(parents=True, exist_ok=True)


__all__ = [
    "ACP_ADAPTERS",
    "AcpAdapterEntry",
    "ProfileBuilder",
    "RuntimeDriver",
    "RuntimeRouter",
    "acp_adapter",
    "acp_runtime_reports",
    "antigravity_report",
    "auth_refresher",
    "build_agent_hosts",
    "build_pi_extensions",
    "build_runtime",
    "build_session_pool",
    "claude_report",
    "codex_report",
    "fallback_lines",
    "login_command",
    "kept_elsewhere_lookup",
    "memory_forgetter",
    "prepare_runtime_files",
    "profile_scaffold",
    "runtime_captions",
    "runtime_lookup",
]
