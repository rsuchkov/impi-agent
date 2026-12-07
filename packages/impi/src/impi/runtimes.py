"""The runtimes impi runs its agents on, built here and nowhere else.

The one module of the application that knows a runtime by name: which driver
stands behind each word an agent's ``runtime.kind`` may use, what a process is
started with, where the agents' processes run, who captions a runtime's
built-in tools and who keeps its login fresh. ``app.py`` composes the engine
over the ``AgentRuntime`` port and asks here for the concrete pieces.

Two drivers today — pi, and Claude Code through its ACP adapter — behind one
``RuntimeRouter``: a turn goes to the driver whose profile it carries, a
question about an agent's conversations to the driver its profile names, and
both drivers keep their live sessions in one ``SessionPool``, so the
deployment's bounds (``RUNTIME_MAX_*``) are bounds on the machine, not on
each runtime apart. ``ProfileBuilder`` maps a spec onto the profile of the
runtime it names; a spec asking for what its runtime has not is refused there,
with the reason, and the agent is not started.
"""

import dataclasses
import logging
import os
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from crucible.config import RUNTIME_CLAUDE, RUNTIME_PI
from crucible.gateways import GatewayConfig
from crucible.ports.agent import AgentProfile, AgentSpec
from crucible.ports.agent.confinement import ProcessScopes
from crucible.ports.agent.runtime import (
    AgentResult,
    AgentRuntime,
    EventCallback,
    PromptImage,
    RuntimeControl,
    RuntimeStats,
    SessionProofs,
    TurnClock,
)
from crucible.ports.agent.ui import UiBridge
from crucible.ports.entitlement import ModelNotAllowed
from crucible.runtimes.acp import (
    AcpProfile,
    AcpRuntime,
    ClaudeAdapter,
    build_acp_profile,
    narrow_acp_profile,
)
from crucible.runtimes.acp.adapters.claude import (
    AUTH_SUBSCRIPTION,
    auth_status,
    cli_path,
)
from crucible.runtimes.acp.adapters.claude import KIND as CLAUDE_ADAPTER
from crucible.runtimes.common.homes import runtime_home
from crucible.runtimes.common.memory import forget_conversation_memory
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
from impi.provisioning import agent_env_key

logger = logging.getLogger(__name__)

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
        if (spec.runtime or self._default_runtime) == RUNTIME_CLAUDE:
            if self._in_container(spec.name):
                raise ValueError(
                    f"it runs on {RUNTIME_CLAUDE}, which cannot run in a container of its own yet — "
                    f"take its AGENTS_HOST_TOKEN__* away or set runtime.kind: {RUNTIME_PI}"
                )
            # The engine's tools reach a claude agent as an MCP server its
            # session is told about, not through its environment: the door
            # goes on the profile, and its variables stay out of the process.
            base = build_acp_profile(spec, adapter=CLAUDE_ADAPTER)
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
    machine is — is the shared pool's, which either driver answers alike.
    """

    def __init__(
        self,
        drivers: Mapping[str, RuntimeDriver],
        *,
        pool: SessionPool[Any],
        default: str,
        runtime_of: Callable[[str], str | None],
    ) -> None:
        if default not in drivers:
            raise ValueError(f"the default runtime {default!r} has no driver among {', '.join(drivers)}")
        self._drivers = dict(drivers)
        self._pool = pool
        self._default = drivers[default]
        self._runtime_of = runtime_of

    # -- which driver ------------------------------------------------------------------

    def driver_for(self, agent: str) -> RuntimeDriver:
        """The driver an agent runs on now, by its profile's word."""
        kind = self._runtime_of(agent)
        return self._drivers.get(kind or "", self._default)

    @staticmethod
    def runtime_of_profile(profile: AgentProfile) -> str:
        if isinstance(profile, AcpProfile):
            return RUNTIME_CLAUDE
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
    ) -> AgentResult:
        return await self._by_profile(profile).run_stateful(
            profile, session_id, message, on_event=on_event, cwd=cwd, images=images,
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

    def has_memory(self, agent: str, session_id: str) -> bool:
        return self.driver_for(agent).has_memory(agent, session_id)

    def memory_updated_at(self, agent: str, session_id: str) -> datetime | None:
        return self.driver_for(agent).memory_updated_at(agent, session_id)

    async def reset(self, agent: str, session_id: str) -> None:
        await self.driver_for(agent).reset(agent, session_id)

    async def drop_session(self, agent: str, session_id: str) -> bool:
        return await self.driver_for(agent).drop_session(agent, session_id)

    async def cancel(self, session_id: str) -> bool:
        # The pool's, whichever driver's session it is.
        return await self._default.cancel(session_id)

    async def join_turn(self, session_id: str, text: str) -> bool:
        return await self._default.join_turn(session_id, text)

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
    ui_bridge: UiBridge | None,
    hosts: HostRouter,
    scopes: ProcessScopes,
    runtime_of: Callable[[str], str | None],
    profile_of: Callable[[str], AgentProfile | None],
) -> RuntimeRouter:
    """The runtime every agent runs on: both drivers over one pool, behind the
    router, both proving their processes' sessions to the tool server with
    ``session_proofs``."""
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
    claude = AcpRuntime(
        ClaudeAdapter(program=settings.claude_acp_bin),
        session_dir=str(settings.resolved_session_dir),
        homes_dir=str(settings.resolved_homes_dir),
        session_proofs=session_proofs,
        extra_env=build_model_env(settings),
        inherit=settings.runtime_env_names(),
        scopes=scopes,
        version=__version__,
        pool=pool,
        profile_of=profile_of,
        ui_bridge=ui_bridge,
    )
    return RuntimeRouter(
        {RUNTIME_PI: pi, RUNTIME_CLAUDE: claude}, pool=pool, default=settings.default_runtime, runtime_of=runtime_of,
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


def memory_forgetter(settings: ImpiSettings, *, spec_of: Callable[[str], AgentSpec | None]) -> ForgetMemory:
    """How a conversation's memory is forgotten outside a running engine — the
    sessions CLI: a pi conversation is files under the session directory, and
    in the agent's container when it has one of its own (its host is asked,
    ``PiHostError`` when it does not answer); a Claude one is a session the
    adapter is asked to delete, from a short-lived process in the agent's
    home. ``spec_of`` reads an agent's profile as the engine would (None for
    one it cannot read); which runtime that names, and what its profile is on
    it, is this module's to know. An agent with no profile has no container
    to ask, as in the engine: its conversations are forgotten as files here,
    whatever token is left in the settings."""
    runtime_of = runtime_lookup(spec_of)

    def profile_of(agent: str) -> AgentProfile | None:
        spec = spec_of(agent)
        if spec is None or spec.runtime != RUNTIME_CLAUDE:
            return None
        return build_acp_profile(spec, adapter=CLAUDE_ADAPTER)

    claude = AcpRuntime(
        ClaudeAdapter(program=settings.claude_acp_bin),
        session_dir=str(settings.resolved_session_dir),
        homes_dir=str(settings.resolved_homes_dir),
        extra_env=build_model_env(settings),
        inherit=settings.runtime_env_names(),
        version=__version__,
        profile_of=profile_of,
    )

    async def forget(agent: str, runtime_session_id: str) -> None:
        if runtime_of(agent) == RUNTIME_CLAUDE:
            await claude.reset(agent, runtime_session_id)
            return
        # What the engine kept before the agent moved to a container of its own goes too.
        forget_conversation_memory(settings.resolved_session_dir, agent, runtime_session_id)
        host = _own_host(settings, agent) if spec_of(agent) is not None else None
        if host is None:
            return
        try:
            await host.forget(agent, runtime_session_id)
        finally:
            await host.aclose()

    return forget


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
) -> HostRouter:
    """Where each agent's runtime runs.

    The default is a child process of this one — what a deployment that has not
    turned the axis on keeps doing, and what the engine falls back to for any
    agent whose own host is not configured yet. An agent gets a host of its own
    the moment there is a token for it, which is what `agent sync` writes when
    it creates the container. A container of its own is pi's today: an agent
    on another runtime is given no host here, and ``ProfileBuilder`` refuses
    to start it (``in_container``) rather than run it in the engine as if it
    had none — the other agents start all the same.
    """
    router = HostRouter(LocalHost(program=settings.pi_bin))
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


def claude_report(
    settings: ImpiSettings, specs: Sequence[AgentSpec], *, join_running_turns: bool,
) -> tuple[list[str], list[str]]:
    """The startup report's and ``impi health``'s lines on the agents that run
    on claude: the adapter's version and each agent's way in — a Claude
    subscription, an API key, or none yet — with what follows from each. The
    first list is said, the second warned. Nothing when no agent runs there."""
    agents = [spec for spec in specs if (spec.runtime or settings.default_runtime) == RUNTIME_CLAUDE]
    if not agents:
        return [], []
    names = ", ".join(spec.name for spec in agents)
    version = installed_package_version(settings.claude_acp_bin)
    if not version:
        return [], [
            f"runtime claude: {settings.claude_acp_bin} is not installed, or not on PATH (CLAUDE_ACP_BIN) — "
            f"{names} will not answer",
        ]
    adapter = ClaudeAdapter(program=settings.claude_acp_bin)
    cli = cli_path(settings.claude_acp_bin)
    said: list[str] = []
    warnings: list[str] = []
    on_subscription: list[str] = []
    for spec in agents:
        home = runtime_home(settings.resolved_homes_dir, spec.name, CLAUDE_ADAPTER)
        env = {**_probe_base_env(), **adapter.environment(home, build_model_env(settings, spec.name))}
        status = auth_status(cli, env)
        if status.error:
            warnings.append(f"{spec.name}: whether it is signed in could not be read: {status.error}")
        elif not status.logged_in:
            warnings.append(
                f"{spec.name} is not signed in — run: impi runtime login {spec.name} "
                f"(or hand it a key: LLM_API_KEY, or {agent_env_key(spec.name, 'LLM_API_KEY')})"
            )
        elif status.method == AUTH_SUBSCRIPTION:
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
        lines.append(
            "JOIN_RUNNING_TURNS: a message during a claude agent's turn joins it only where the adapter "
            "takes steering; otherwise it waits for the next turn"
        )
    return lines, warnings


def _probe_base_env() -> dict[str, str]:
    """What a short-lived CLI run needs of this process's environment: where
    programs are, and a home and a temp directory to touch nothing else."""
    return {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL") if name in os.environ}


def login_command(settings: ImpiSettings, agent: str) -> tuple[list[str], dict[str, str], Path]:
    """How ``agent`` is signed in by hand: Claude Code's own ``auth login``,
    pointed at the agent's home so the login is this agent's and no other's.
    The argv, the environment to run it in (this process's, plus the home),
    and the home itself, for the operator to be told where the login went."""
    adapter = ClaudeAdapter(program=settings.claude_acp_bin)
    home = runtime_home(settings.resolved_homes_dir, agent, CLAUDE_ADAPTER)
    env = {**os.environ, **adapter.environment(home, {})}
    return [cli_path(settings.claude_acp_bin), "auth", "login"], env, home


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
    "ProfileBuilder",
    "RuntimeDriver",
    "RuntimeRouter",
    "auth_refresher",
    "build_agent_hosts",
    "build_pi_extensions",
    "build_runtime",
    "build_session_pool",
    "claude_report",
    "fallback_lines",
    "login_command",
    "kept_elsewhere_lookup",
    "memory_forgetter",
    "prepare_runtime_files",
    "runtime_captions",
    "runtime_lookup",
]
