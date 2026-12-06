"""The runtime impi runs its agents on, built here and nowhere else.

The one module of the application that knows a runtime by name: which driver
backs the ``AgentRuntime`` port, what its process is started with, where the
agents' processes run, who captions its built-in tools and who keeps its login
fresh. ``app.py`` composes the engine over the port and asks here for the
concrete pieces. When a second runtime arrives, the choice by an agent's
``runtime.kind`` is made here, and ``app.py`` does not change.
"""

import logging
from collections.abc import Callable, Sequence
from pathlib import Path

from crucible.ports.agent import AgentSpec
from crucible.ports.agent.confinement import ProcessScopes
from crucible.ports.agent.runtime import SessionProofs
from crucible.ports.agent.ui import UiBridge
from crucible.runtimes.pi import EXTENSION_PATH, HostRouter, LocalHost, RemoteHost
from crucible.runtimes.pi.auth_file import runtime_agent_dir
from crucible.runtimes.pi.auth_refresh import AuthRefresher
from crucible.runtimes.pi.captions import PiBuiltinCaptions
from crucible.runtimes.pi.runtime import PiRuntime
from crucible.runtimes.pi.storage import prepare_runtime_agent_dir
from impi.config import ImpiSettings
from impi.deployment_report import agents_dir_extensions
from impi.profiles import build_pi_env

logger = logging.getLogger(__name__)


def build_runtime(
    settings: ImpiSettings,
    *,
    session_proofs: SessionProofs,
    ui_bridge: UiBridge | None,
    hosts: HostRouter,
    scopes: ProcessScopes,
) -> PiRuntime:
    """The runtime every agent runs on, over the shared pool with the
    deployment's bounds."""
    return PiRuntime(
        pi_bin=settings.pi_bin,
        session_dir=str(settings.resolved_session_dir),
        max_concurrent_sessions=settings.runtime_max_concurrent_sessions,
        max_sessions_per_agent=settings.runtime_max_sessions_per_agent,
        idle_ttl=settings.runtime_session_idle_ttl,
        acquire_timeout=settings.runtime_acquire_timeout_s,
        evict_idle_on_pressure=settings.runtime_evict_idle_on_pressure,
        session_proofs=session_proofs,
        extra_env=build_pi_env(settings),
        inherit=settings.runtime_env_names(),
        extra_extensions=build_pi_extensions(settings),
        ui_bridge=ui_bridge,
        hosts=hosts,
        scopes=scopes,
    )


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
    it creates the container.
    """
    router = HostRouter(LocalHost(program=settings.pi_bin))
    if not settings.agent_hosts_enabled:
        return router
    library = settings.resolved_skills_path
    for spec in specs:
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


def runtime_captions() -> PiBuiltinCaptions:
    """Who captions a call of the runtime's own built-in tools for the person
    watching — after the deployment's tools have had their say."""
    return PiBuiltinCaptions()


def auth_refresher(settings: ImpiSettings) -> AuthRefresher:
    """Who keeps the runtime's login fresh while the engine runs."""
    return AuthRefresher(program=settings.pi_bin)


def prepare_runtime_files() -> None:
    """The runtime's own files a confined process may only read, created
    before its first process starts."""
    prepare_runtime_agent_dir(runtime_agent_dir())
