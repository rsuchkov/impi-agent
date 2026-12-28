"""What the engine says about its own deployment: at startup in its log, and on
request in `impi health`. One place, so the two cannot disagree — which agents
run, whether a receiver is needed, how each agent's process is confined and
which of them can read their neighbours' environments, and which models each
agent falls back to and which of those it has no login for, and which
providers people may connect their accounts at.
"""

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from crucible.confinement import NET_ABI, GVisor, MechanismUnavailable
from crucible.connections.callback import CONNECT_PATH
from crucible.gateways import GatewayConfig, needs_http_receiver
from crucible.ports.agent import AgentSpec
from crucible.profiles import ProfileStore
from impi.config import ImpiSettings
from impi.connections_config import ASSERTED_IDENTITY_GATEWAYS, ConnectionProvider

# What lets a process read a neighbour's /proc/<pid>/environ: a shell, or a
# built-in that reads files.
_ENVIRON_READERS = frozenset({"bash", "read", "grep", "edit"})

SHARED_PROCESS_WARNING = (
    "agents %s run unconfined in the engine's own process space with a shell: each "
    "can read the environment of every other process here — the engine's own, "
    "support's, every other agent's tool token and session proofs "
    "(/proc/<pid>/environ). The boundary is confinement (RUNTIME_CONFINEMENT, on a "
    "kernel with Landlock) or a container per agent — docs/security.md"
)


def select_specs(settings: ImpiSettings, user_store: ProfileStore, engine_store: ProfileStore) -> list[AgentSpec]:
    """The agents the engine builds: the user's (all, or AGENTS_ENABLED) and
    its own. Whether each runs is its gateway's to say."""
    names = settings.enabled_agent_names()
    users = user_store.list() if names is None else [user_store.get(name) for name in names]
    return [*users, *engine_store.list()]


def needs_receiver(configs: Iterable[GatewayConfig | None]) -> bool:
    """Whether any running agent's platform calls back over HTTP."""
    return any(cfg is not None and needs_http_receiver(cfg.kind) for cfg in configs)


def shared_process_agents(
    specs: Sequence[AgentSpec],
    *,
    in_process: Callable[[str], bool],
    confined: Callable[[str], bool] = lambda _name: False,
) -> tuple[str, ...]:
    """The user's agents that run in the engine's process space unconfined AND
    can read a neighbour's environment. One is enough: the engine itself and
    its own agent (support) are always neighbours, and their environments are
    the engine's. A confined process cannot read another's environment — the
    kernel refuses it outside the process's own domain — so it is not one of
    them. See docs/security.md."""
    return tuple(sorted(
        spec.name for spec in specs
        if in_process(spec.name) and not confined(spec.name) and _ENVIRON_READERS & set(spec.tools)
    ))


def confinement_line(levels: Mapping[str, str], abi: int) -> str:
    """What confines the agents' processes and which run without it. ``abi``
    0: the kernel has no Landlock, and every level is a wish."""
    if not abi:
        return "confinement: this kernel has no Landlock — every agent's process runs unconfined"
    confined = ", ".join(f"{n}={lvl}" for n, lvl in sorted(levels.items()) if lvl != "off")
    off = ", ".join(sorted(n for n, lvl in levels.items() if lvl == "off"))
    return f"confinement: Landlock ABI {abi}; {confined or 'no agent confined'}; unconfined: {off or 'none'}"


def network_line(ports: Sequence[int], abi: int) -> str:
    """What a confined process may connect to, or why the network is not
    restricted: the kernel (no Landlock, or one before network rules) or the
    setting (no port named). The services' ports are the process's own
    environment's and differ by process; the line names the rule."""
    if not abi:
        return "network: not restricted — this kernel has no Landlock"
    if abi < NET_ABI:
        return f"network: not restricted — Landlock ABI {abi} has no network rules (ABI {NET_ABI}, Linux 6.7)"
    if not ports:
        return "network: not restricted — RUNTIME_NETWORK_PORTS is empty"
    named = ", ".join(str(p) for p in ports)
    return f"network: a confined process connects to tcp ports {named} and the services its environment points it at; binds none"


INSIDE_GVISOR_WARNING = (
    "the engine itself runs inside a gVisor sandbox: the machine beneath is protected "
    "from it, and nothing keeps one conversation's process from another's in here — "
    "gVisor's kernel has no Landlock, and a sandbox does not start inside a sandbox. "
    "See docs/gvisor.md"
)


@dataclass(frozen=True)
class GVisorState:
    """What the report says of the gVisor mechanism, asked of the machine once:
    how it describes itself, why no sandbox starts here (None: one does), and
    whether a sandbox's network is its own."""

    described: str
    refusal: str | None
    own_network: bool

    @classmethod
    def of(cls, mechanism: GVisor) -> "GVisorState":
        try:
            mechanism.check_available()
        except MechanismUnavailable as exc:
            refusal: str | None = str(exc)
        else:
            refusal = None
        return cls(described=mechanism.described(), refusal=refusal, own_network=mechanism.own_network)


def gvisor_confinement_line(
    levels: Mapping[str, str], state: GVisorState, in_container: Collection[str] = (), *, abi: int = 0
) -> str:
    """What holds the agents' processes under the gVisor mechanism — or that
    none the engine starts will start, which is what a sandbox that cannot
    start means. An agent in a container of its own is not the sandbox's: no
    sandbox starts inside that container, and it is held there by Landlock
    where the kernel has it (``abi``)."""
    held = sorted(n for n in in_container if levels.get(n, "off") != "off")
    elsewhere = ""
    if held:
        how = "held by Landlock there" if abi else "unconfined there (this kernel has no Landlock)"
        elsewhere = f"; in a container of its own, {how}: {', '.join(held)}"
    if state.refusal is not None:
        return (
            f"confinement: gVisor cannot hold a process here — {state.refusal}; no confined agent's process "
            f"the engine starts will start (RUNTIME_CONFINEMENT_MECHANISM=gvisor never runs one unconfined instead)"
            f"{elsewhere}"
        )
    confined = ", ".join(f"{n}={lvl}" for n, lvl in sorted(levels.items()) if lvl != "off" and n not in in_container)
    off = ", ".join(sorted(n for n, lvl in levels.items() if lvl == "off"))
    return f"confinement: {state.described}; {confined or 'no agent in a sandbox'}; unconfined: {off or 'none'}{elsewhere}"


def gvisor_network_line(state: GVisorState, ports: Sequence[int]) -> str:
    """What a sandboxed process reaches. Its own network reaches the internet
    on every port: gVisor restricts this machine's side, not the far one."""
    if not state.own_network:
        return "network: not restricted — RUNTIME_GVISOR_NETWORK=host is this machine's network as it is"
    named = f", tcp ports {', '.join(str(p) for p in ports)}" if ports else ""
    return (
        "network: a sandboxed process has a network of its own — the internet, and of this machine only "
        f"these on its loopback: the services the process's environment points it at{named} and the ports "
        "its profile names"
    )


def shared_dirs_line(specs: Sequence[AgentSpec], root: Path) -> str | None:
    """Which directories agents share, and who: one line, or None when no
    agent names any — the operator sees at a glance what two agents can
    hand each other outside the chat."""
    by_name: dict[str, list[str]] = {}
    for spec in specs:
        for name in spec.shared_dirs:
            by_name.setdefault(name, []).append(spec.name)
    if not by_name:
        return None
    shares = "; ".join(f"{name} ({', '.join(agents)})" for name, agents in sorted(by_name.items()))
    return f"shared dirs under {root}: {shares}"


def confinement_report(
    specs: Sequence[AgentSpec],
    configs: Mapping[str, GatewayConfig | None],
    engine_names: frozenset[str] | set[str],
    *,
    level_for: Callable[[str], str],
    abi: int,
    in_process: Callable[[str], bool],
    gvisor: GVisorState | None = None,
) -> tuple[str, str | None]:
    """The confinement line, and the shared-process warning when one is due —
    over the agents that run (those with a gateway). Under the gVisor
    mechanism (``gvisor``) an agent's process in the engine is in a sandbox or
    is not started; one in a container of its own is held by Landlock there,
    as ``abi`` says."""
    running = [s for s in specs if configs.get(s.name) is not None]
    levels = {s.name: level_for(s.name) for s in running}
    if gvisor is not None:
        line = gvisor_confinement_line(levels, gvisor, [s.name for s in running if not in_process(s.name)], abi=abi)
    else:
        line = confinement_line(levels, abi)
    shared = shared_process_agents(
        [s for s in running if s.name not in engine_names],
        in_process=in_process,
        confined=lambda name: (gvisor is not None or bool(abi)) and level_for(name) != "off",
    )
    return line, (SHARED_PROCESS_WARNING % ", ".join(shared)) if shared else None


def fallback_report(
    specs: Sequence[AgentSpec],
    configs: Mapping[str, GatewayConfig | None],
    *,
    providers_for: Callable[[str], Collection[str]],
    request_timeout_for: Callable[[AgentSpec], float | None] | None = None,
) -> tuple[str | None, list[str]]:
    """Which running agents move on to which models when theirs fails, as the
    operator wrote it — and the warnings: the fallback models whose provider
    the runtime that agent runs on has no login or definition for
    (``providers_for``), which it would refuse to switch to; and an agent whose
    ``idle_timeout`` ends a stalled turn before the runtime's own request
    timeout (``request_timeout_for``, seconds, None = never) would fail the
    request — a model that takes the request and never answers is then never
    a failure the fallback models take over from. (None, []) when no agent
    names any fallback models."""
    with_fallbacks = {s.name: s for s in specs if configs.get(s.name) is not None and s.fallback_models}
    if not with_fallbacks:
        return None, []
    # Not "fallback: " — that is how the runtime words a switch, and an
    # operator searching the log for switches should find switches.
    line = "fallback models: " + "; ".join(
        f"{name}: {' → '.join(spec.fallback_models)}" for name, spec in sorted(with_fallbacks.items())
    )
    missing = [
        f"{name} → {ref}" for name, spec in sorted(with_fallbacks.items())
        for ref in spec.fallback_models if ref.partition("/")[0] not in providers_for(name)
    ]
    warnings: list[str] = []
    if missing:
        warnings.append(
            "fallback models with no login or definition for their provider where the agent "
            "runs: " + ", ".join(missing) + " — the runtime will not switch to them (an agent "
            "in its own container has the credential file alone, not models.json; a key taken "
            "from the environment is not seen here)"
        )
    if request_timeout_for is not None:
        stalled = []
        for name, spec in sorted(with_fallbacks.items()):
            if not spec.idle_timeout:
                continue
            request = request_timeout_for(spec)
            if request is None or request >= spec.idle_timeout:
                stalled.append(f"{name} (idle_timeout {spec.idle_timeout:g}s, request {_seconds(request)})")
        if stalled:
            warnings.append(
                "a stalled turn is ended by idle_timeout before the runtime's own request timeout "
                "(httpIdleTimeoutMs) fails the request, so a model that takes the request and never "
                "answers is never a failure the fallback models take over from: " + ", ".join(stalled)
                + " — set httpIdleTimeoutMs below idle_timeout in the agent's .pi/settings.json "
                "(or the runtime's settings.json), or raise idle_timeout"
            )
    return line, warnings


def _seconds(value: float | None) -> str:
    return "never" if value is None else f"{value:g}s"


_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass
class ConnectionsReport:
    line: str | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def connections_report(
    settings: ImpiSettings,
    providers: Mapping[str, ConnectionProvider],
    configs: Mapping[str, GatewayConfig | None],
    *,
    tools_on: bool,
    widgets_on: bool,
) -> ConnectionsReport:
    """Which providers people may connect to and from which agents, the address
    to register with each, and what keeps a connect from finishing or a tool
    from acting. An empty report when no provider is configured."""
    report = ConnectionsReport()
    if not providers:
        return report
    running = sorted(name for name, cfg in configs.items() if cfg is not None)
    report.line = (
        "connections: " + "; ".join(
            f"{name} (agents: {', '.join(p.agents) if p.agents is not None else 'all'})"
            for name, p in sorted(providers.items())
        )
        + f" — register {settings.connections_redirect_uri} as the redirect URI with each"
        + (
            f"; a credential is entered at {settings.connections_public_url.rstrip('/')}{CONNECT_PATH}/<link>"
            if any(p.takes_credential for p in providers.values()) else ""
        )
        + f"; people connect with /{settings.connections_command} in a direct message"
    )
    if not settings.sealing_keys():
        report.errors.append(
            "CONNECTIONS_KEYS is empty: the engine will not start with connections configured "
            "— generate a key with `impi connections key`"
        )
    if not settings.connections_public_url:
        report.errors.append(
            "CONNECTIONS_PUBLIC_URL is empty: the engine will not start with connections "
            "configured — set the address a person's browser reaches the callback on"
        )
    else:
        url = urlsplit(settings.connections_public_url)
        if url.scheme != "https" and (url.hostname or "") not in _LOOPBACK:
            report.warnings.append(
                f"CONNECTIONS_PUBLIC_URL is {url.scheme}:// — the code a provider sends back, and a "
                "credential a person enters on the form, travel in clear; put the callback behind TLS"
            )
    for name, p in sorted(providers.items()):
        if p.takes_credential and not p.match_email:
            report.warnings.append(
                f"CONNECTION_MATCH_EMAIL__{name.upper().replace('-', '_')} is off for a credential provider: the form "
                "cannot tell who pastes, so a link forwarded to somebody else connects their credential under the "
                "person the link was made for; the form names that person, and nothing else stands in the way"
            )
    if not widgets_on:
        report.warnings.append(
            "interactivity is off (INTEGRATIONS_ENABLED): the connections screen has no way to "
            "open, so nobody can connect an account"
        )
    if not tools_on:
        report.warnings.append(
            "the tool server is off (TOOL_ENABLED): people can connect, but no agent can act "
            "as them"
        )
    for name, p in sorted(providers.items()):
        allowed = running if p.agents is None else [a for a in p.agents if a in running]
        unknown = [] if p.agents is None else [a for a in p.agents if a not in running]
        if unknown:
            report.warnings.append(
                f"CONNECTION_AGENTS__{name.upper().replace('-', '_')} names agents this engine "
                f"does not run: {', '.join(unknown)}"
            )
        asserted = [
            a for a in allowed if (cfg := configs.get(a)) is not None and cfg.kind in ASSERTED_IDENTITY_GATEWAYS
        ]
        if asserted:
            report.warnings.append(
                f"{name} is not offered to {', '.join(asserted)}: on the ws and http gateways the "
                "user id is whatever the calling program says, so one program's user cannot be told "
                "from another's — nobody there may act as a connected account"
            )
    return report


def agents_dir_extensions(ext_root: Path, names: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What the agents directory offers and what the deployment chose:
    (present, enabled), both sorted, the second a subset of the first in the
    order the operator named them."""
    present = tuple(sorted(
        index.parent.name for index in ext_root.glob("*/index.ts") if index.is_file()
    ))
    enabled = tuple(name for name in names if name in present)
    return present, enabled
