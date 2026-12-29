"""Composition root: the ONLY place where concrete adapters meet each other.

Everything is wired by constructor from one Settings instance — no globals.
Adding a gateway/runtime/store = build a different concrete here, same ports.
The App manifest holds PORTS where a port suffices (runtime, sessions), so
swapping a concrete never touches the run loop.

Multi-agent model: one engine process hosts N gateways (one bot account per
agent) sharing one runtime, one store and one registry.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import random
import secrets
import signal
import socket
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib import metadata
from typing import TYPE_CHECKING

from crucible.approvals import PendingApprovals
from crucible.attachment_retention import run_attachment_sweeps
from crucible.attachments import AttachmentStore
from crucible.budget import BudgetAdmission
from crucible.confinement import NET_ABI, GVisor, inside_gvisor, landlock_abi
from crucible.conversation_files import (
    conversation_files_dir_lookup,
    conversation_lookup,
    engine_turns_lookup,
)
from crucible.conversation_profiles import EntitledProfiles, GatewayEntitlements
from crucible.engine_state import tell_engine_state
from crucible.flows.agent_flow import AgentFlow, TurnTracer
from crucible.flows.coalescer import MessageCoalescer
from crucible.flows.owned import OwnedFlow
from crucible.flows.tracers import TracerByGateway
from crucible.gateways import (
    LEASE_TTL_S,
    GatewayConfig,
    GatewayFactory,
    GatewayHandle,
    LeasedGateway,
)
from crucible.gateways.delegation import (
    DelegationChatClient,
    TrustedDelegationChatClient,
)
from crucible.gateways.http import (
    HttpHub,
    HttpTurns,
    HubForwarder,
    InternalRoutes,
    TokenCallers,
)
from crucible.gateways.mattermost import MattermostCallbackCodec
from crucible.gateways.ws import WsHub
from crucible.interactions import (
    AgentSink,
    InteractionsServer,
    InteractionWiring,
    MappingPresence,
    ToolTrace,
    TraceScreen,
)
from crucible.interactions.builtin_gate import BuiltinCallGate
from crucible.interactions.delegation import (
    DelegationProgress,
    DelegationTurnTracer,
    EngineDelegationService,
    TrustedLinkRegistry,
)
from crucible.interactions.files import ChatFileService, default_roots
from crucible.interactions.reading import ChatMessageReader
from crucible.interactions.screens import ScreenRegistry
from crucible.interactions.tooltrace import sweep_traces
from crucible.loopguard import LoopGuard
from crucible.mcp import CheckReport, McpLibrary, McpServers, PersonListingEntitlements
from crucible.model_proxy import ModelProxy
from crucible.ports.admission import TurnAdmission
from crucible.ports.agent import (
    AgentProfile,
    AgentRuntime,
    AgentSpec,
    CallCaptions,
    ChainedCaptions,
    RuntimeControl,
)
from crucible.ports.agent.spec import Budget, TrustedAgent
from crucible.ports.attachments import FileKeeper, ReceivedFiles
from crucible.ports.chat.flow import Flow
from crucible.ports.chat.gateway import (
    GATEWAY_DELEGATION,
    GATEWAY_HTTP,
    GATEWAY_MATTERMOST,
    GATEWAY_SLACK,
    GATEWAY_TRUSTED_DELEGATION,
    GATEWAY_WS,
    AgentIdentity,
)
from crucible.ports.chat.keying import AuthorKey, ConversationKey, PlatformKey
from crucible.ports.chat.reading import READ_MESSAGE_TOOL
from crucible.ports.entitlement import EntitlementSource, ProfileNarrowing
from crucible.ports.lease import Leases
from crucible.ports.replica import Replica, Replicas
from crucible.ports.telemetry import CONTENT_NONE, Telemetries, Telemetry
from crucible.process_scopes import AgentProcessScopes
from crucible.profiles import CompositeProfileStore, ProfileStore
from crucible.profiles.errors import ProfileError
from crucible.reloader import ProfileReloader
from crucible.replica_heartbeat import ReplicaHeartbeat
from crucible.runtime_storage import prepare_runtime_storage
from crucible.scheduler.admin import TaskAdmin
from crucible.scheduler.service import Scheduler
from crucible.skills import SkillLibrary
from crucible.store import open_store
from crucible.store.base import Store, TaskRecord
from crucible.tools import SessionProofBook, ToolRunner, ToolServer, ToolWiring
from crucible.tools.base import CAP_CONFIRMATION
from crucible.turns import TurnRegistry
from crucible.unit import AgentUnit
from impi.config import ImpiSettings
from impi.connections import ConnectedAccounts, RedrawOnConnect, build_connections
from impi.connections_screen import ConnectionsScreen
from impi.deployment_report import (
    INSIDE_GVISOR_WARNING,
    GVisorState,
    confinement_report,
    connections_report,
    gvisor_network_line,
    needs_receiver,
    network_line,
    select_specs,
    shared_dirs_line,
)
from impi.engine_tools import engine_tool_registry
from impi.gateways import resolve_gateways
from impi.profiles import IMPI_ROOT, open_profile_stores
from impi.provisioning import ensure_receiver_secret
from impi.registry import RegistryService
from impi.runtimes import (
    ProfileBuilder,
    acp_runtime_reports,
    auth_refresher,
    build_agent_hosts,
    build_runtime,
    fallback_lines,
    prepare_runtime_files,
    runtime_captions,
    runtime_lookup,
    tools_the_runtime_lacks,
)
from impi.scheduling import PresenceNotifier, RuntimePromptRunner, SinkTurnDispatcher
from impi.skill_screen import SkillScreen
from impi.task_screen import TaskScreen
from impi.telemetry import LogTelemetry

if TYPE_CHECKING:
    from crucible.runtimes.pi.auth_refresh import AuthRefresher
    from crucible.telemetry_otel import OtelTelemetry

logger = logging.getLogger(__name__)


# An agent's profile by name, as it is when asked (a reload replaces it); None
# for another agent's name.
SpecLookup = Callable[[str], AgentSpec | None]


def _keying(settings: ImpiSettings) -> ConversationKey:
    """How a conversation is keyed: the platform's id, or — with
    CHANNEL_CONVERSATION_PER_AUTHOR — a channel's and a thread's per person
    who speaks to the agent there."""
    return AuthorKey() if settings.channel_conversation_per_author else PlatformKey()


def _trace_exporter(settings: ImpiSettings) -> "OtelTelemetry | None":
    """The trace exporter, when ``TELEMETRY_OTLP_ENDPOINT`` names a collector.
    Imported here and not at the top for the same reason the Mongo store is:
    the OpenTelemetry packages are the ``otel`` extra, and a deployment that
    sends no traces must not need them."""
    if not settings.telemetry_otlp_endpoint:
        return None
    try:
        from crucible.telemetry_otel import OtelTelemetry  # noqa: PLC0415
    except ImportError as exc:
        raise ValueError(
            "TELEMETRY_OTLP_ENDPOINT needs the 'otel' extra: install impi[otel] (crucible-kit[otel])"
        ) from exc
    return OtelTelemetry.to_endpoint(
        settings.telemetry_otlp_endpoint, headers=settings.otlp_headers(), service_name=settings.telemetry_service_name,
    )


# The variable naming the directory an agent's process writes files to send:
# its agent's, or its conversation's when it is confined to one.
FILES_DIR_ENV = "AGENT_FILES_DIR"
# The variable naming one directory an agent shares with others:
# AGENT_SHARED_DIR__<NAME>, the name upper-cased with hyphens as underscores.
SHARED_DIR_ENV_PREFIX = "AGENT_SHARED_DIR__"

def _spec_or_none(profiles: ProfileStore, name: str) -> AgentSpec | None:
    try:
        return profiles.get(name)
    except ProfileError:
        return None


@dataclass
class App:
    settings: ImpiSettings
    runtime: AgentRuntime
    sessions: Store  # the one store, every facet: sessions, traces, cards, forms...
    registry: RegistryService
    units: list[AgentUnit]
    # The engine's tools (None when disabled) and the HTTP door the runtimes
    # reach them through: pi's bridge posts to it, a claude agent's model
    # speaks MCP with it.
    tool_runner: ToolRunner | None
    tool_server: ToolServer | None
    integrations: InteractionsServer | None
    reloader: ProfileReloader
    # The commands the engine answers itself. Which words are bound is a wiring
    # decision worth being able to assert on: an unbound one silently becomes an
    # ordinary agent turn.
    screens: ScreenRegistry
    ws_hub: WsHub | None = None
    http_hub: HttpHub | None = None
    scheduler: Scheduler | None = None
    # The tool widget under a reply. None when interactivity or the widget is
    # off; the screen that answers its clicks is registered either way.
    tracer: ToolTrace | None = None
    # Keeps the runtime's OAuth login fresh, so a confined process — which may
    # only read the credential — never has to refresh it itself.
    auth_refresher: AuthRefresher | None = None
    # People's own accounts at a provider — an OAuth one, or a system that
    # takes a credential the person enters — and the pages their browser
    # reaches. None when no provider is configured.
    connections: ConnectedAccounts | None = None
    # Each agent's own user id on its platform, filled as the gateways log in:
    # what tells a command typed in the agent's direct message from one typed
    # in somebody else's.
    agent_user_ids: dict[str, str] = dataclasses.field(default_factory=dict)
    # The tool wiring (allowlists, per-gateway capabilities) and the live presence
    # map (agent -> its sink and chat clients), for whoever operates the app.
    tools: ToolWiring | None = None
    sinks_by_agent: dict[str, AgentSink] = dataclasses.field(default_factory=dict)
    # This replica among the others sharing the store, when there are others:
    # its heartbeat (alive while it beats) and its client for their hubs.
    heartbeat: ReplicaHeartbeat | None = None
    forwarder: HubForwarder | None = None
    # Where the engine tells what it did (packages/crucible/docs/telemetry.md); None tells nothing.
    telemetry: Telemetry | None = None
    # The trace exporter among the receivers, when TELEMETRY_OTLP_ENDPOINT names
    # a collector: flushed and closed at stop.
    trace_exporter: "OtelTelemetry | None" = None
    # The runtime's control side (its sessions, their state), for the loops
    # that read it after the build.
    control: RuntimeControl | None = None
    # Where files land; None when attachments are off.
    attachments: AttachmentStore | None = None
    # The deployment's MCP servers, connected at start and closed at stop.
    mcp_servers: McpServers | None = None
    # Tasks agents hand one another: recovered at start, let go at stop.
    delegation: EngineDelegationService | None = None


def _engine_version() -> str:
    """The running build, recorded in the scheduler's heartbeat so a stale row
    names the version that wrote it."""
    try:
        return metadata.version("impi")
    except metadata.PackageNotFoundError:  # a source checkout without an install
        return ""


def _signal_reload() -> None:
    """Re-read the agent profiles in place — the same thing SIGHUP from `impi
    reload` does, raised from inside the process that installs the handler."""
    os.kill(os.getpid(), signal.SIGHUP)



# Gateway kinds that hold a connection the platform pushes events into (a bot's
# websocket, Socket Mode) — the ones that must run in one process at a time. The
# http and ws gateways are servers behind whatever balances them; nothing to lease.
CONNECTION_GATEWAYS = frozenset({GATEWAY_MATTERMOST, GATEWAY_SLACK})


def _posting_tools(tools: ToolWiring) -> frozenset[str]:
    """The registry's tools whose call puts something in front of a person
    (``speaks_to_user`` or ``posts_to_user``): a turn that called one and wrote
    nothing has reached them."""
    registry = tools.registry
    if registry is None:
        return frozenset()
    return frozenset(
        name for name in registry.names()
        if (tool := registry.get(name)) is not None and (tool.speaks_to_user or tool.posts_to_user)
    )


def _build_unit(
    spec: AgentSpec,
    handles: dict[str, GatewayHandle],
    profile: AgentProfile,
    *,
    runtime: AgentRuntime,
    control: RuntimeControl,
    narrow: ProfileNarrowing,
    sessions: Store,
    interactions: InteractionWiring,
    sinks_by_agent: dict[str, AgentSink],
    inline_image_max_bytes: int,
    inline_image_max_pixels: int,
    history_max_chars: int,
    history_message_max_chars: int,
    tracer: TurnTracer | None,
    turns: TurnRegistry,
    captions: CallCaptions,
    posting_tools: Collection[str] = (),
    tools: ToolWiring,
    file_keeper: FileKeeper | None = None,
    received_files_of: Callable[[str, str], ReceivedFiles] | None = None,
    telemetry: Telemetry | None = None,
    telemetry_content: str = CONTENT_NONE,
    join_running_turns: bool = False,
    keying: ConversationKey | None = None,
    replica: Replica | None = None,
    replicas: Replicas | None = None,
    forwarder: HubForwarder | None = None,
    trusted: TrustedLinkRegistry,
    delegation_progress: DelegationProgress,
    admission: TurnAdmission,
    person_listing_entitlements: Callable[[SpecLookup], EntitlementSource] | None = None,
) -> AgentUnit:
    # The agent's profile as it is now: a reload puts a new one on the unit,
    # and what a conversation is entitled to is read off that one — a tool the
    # reload gave the agent is in the ceiling of its next turn.
    built: list[AgentUnit] = []

    def spec_now(name: str) -> AgentSpec | None:
        current = built[0].spec if built else spec
        return current if name == current.name else None

    # An agent whose profile gives a gateway, or a channel, fewer tools runs
    # each conversation with what its place allows; every other agent runs
    # with its own profile and is never asked.
    by_gateway = bool(spec.tools_by_gateway) or spec.tools_in_channels is not None
    # A server that lists its tools to a person gives each conversation the
    # tools it lists to its person; the gateway's rule, where the profile has
    # one, is asked first and hands its ceiling on.
    entitlements: EntitlementSource | None = (
        person_listing_entitlements(spec_now) if person_listing_entitlements is not None else None
    )
    if by_gateway:
        entitlements = GatewayEntitlements(spec_now, inner=entitlements)
    flow = AgentFlow(
        runtime, profile, sessions,
        agent_name=spec.name, posting_tools=posting_tools, file_keeper=file_keeper, telemetry=telemetry,
        telemetry_content=telemetry_content, keying=keying,
        received_files_of=received_files_of,
        inline_image_max_bytes=inline_image_max_bytes,
        inline_image_max_pixels=inline_image_max_pixels,
        history_max_chars=history_max_chars,
        history_message_max_chars=history_message_max_chars,
        # A cut message in the history names read_message where the turn has
        # it: the conversation's tools as the server will serve them, asked
        # once the turn's profile has written them.
        can_read_messages=lambda runtime_session_id: READ_MESSAGE_TOOL in tools.conversation_tools(spec.name, runtime_session_id),
        tracer=tracer,
        # A ws service speaking protocol 2 follows its turns through the
        # gateway's chat client, chosen by the gateway the turn came through.
        followers={kind: handle.follower for kind, handle in handles.items() if handle.follower is not None},
        turns=turns,
        captions=captions,
        # A conversation the runtime has forgotten (sessions wiped, an operator's
        # reset) gets its thread replayed again instead of starting mid-air.
        control=control,
        entitlements=entitlements,
        conversation_profiles=(
            EntitledProfiles(tools, narrow, spec_of=spec_now)
            if entitlements is not None else None
        ),
        # What every turn cost goes to the ledger; an agent with a daily budget
        # is held to it before a turn (its per-turn budget is the runtime's).
        # The rule is the one the clicks are asked of (``build_app``).
        ledger=sessions,
        admission=admission,
    )
    served: Flow = flow
    if replica is not None and replicas is not None and forwarder is not None:
        # A conversation runs where it lives: another replica's, alive, gets
        # the batch over its hub; a message through a gateway nothing else can
        # answer from takes the conversation here.
        served = OwnedFlow(
            flow, replicas, replica, forwarder, agent=spec.name, forwarded=CONNECTION_GATEWAYS, keying=keying,
        )
    coalescer = MessageCoalescer(
        served, on_arrival=interactions.on_arrival_for(spec.name), agent=spec.name,
        join_running_turns=join_running_turns, keying=keying,
    )
    # Record the agent's live presence in the app-owned registry; interactions read
    # it lazily through MappingPresence. One sink, a chat client per gateway, the
    # first gateway the default — and the engine's own door beside them, so a
    # turn on a task another agent handed on posts to its own conversation and
    # not to the agent's default platform (a headless agent has only this one).
    kinds = list(handles)
    sinks_by_agent[spec.name] = AgentSink(
        sink=coalescer,
        gateways={
            **{kind: handle.chat for kind, handle in handles.items()},
            GATEWAY_DELEGATION: DelegationChatClient(keeps=False),
            GATEWAY_TRUSTED_DELEGATION: TrustedDelegationChatClient(trusted, keeps=False),
        },
        default=kinds[0] if kinds else GATEWAY_DELEGATION,
    )
    unit = AgentUnit(
        spec=spec, flow=flow,
        gateways={kind: handle.create_gateway(coalescer) for kind, handle in handles.items()},
    )
    built.append(unit)
    return unit


def _build_units(
    specs: list[AgentSpec],
    configs: dict[str, list[GatewayConfig]],
    engine_names: set[str],
    *,
    settings: ImpiSettings,
    runtime: AgentRuntime,
    control: RuntimeControl,
    narrow: ProfileNarrowing,
    sessions: Store,
    gateway_factory: GatewayFactory,
    tools: ToolWiring,
    captions: CallCaptions,
    file_keeper: FileKeeper | None = None,
    received_files_of: Callable[[str, str], ReceivedFiles] | None = None,
    telemetry: Telemetry | None = None,
    telemetry_content: str = CONTENT_NONE,
    profiles: ProfileBuilder,
    interactions: InteractionWiring,
    sinks_by_agent: dict[str, AgentSink],
    tracer: ToolTrace | None,
    http_turns: HttpTurns | None,
    turns: TurnRegistry,
    leases: Leases,
    instance: str,
    replica: Replica | None = None,
    replicas: Replicas | None = None,
    forwarder: HubForwarder | None = None,
    trusted: TrustedLinkRegistry,
    delegation_progress: DelegationProgress,
    admission: TurnAdmission,
    person_listing_entitlements: Callable[[SpecLookup], EntitlementSource] | None = None,
) -> list[AgentUnit]:
    units: list[AgentUnit] = []
    for spec in specs:
        handles: dict[str, GatewayHandle] = {}
        if spec.headless:
            # Nobody talks to it: no platform account, so no gateway, whatever
            # tokens the deployment holds. It is reached by a task alone.
            logger.info("agent %s is headless: reached only by a task another agent hands it", spec.name)
        for config in configs.get(spec.name) or []:
            handle = gateway_factory.create(spec.name, config)
            if handle is None:
                continue  # unknown gateway kind (factory logged why)
            handles[config.kind] = handle
        if not handles and not spec.headless:
            continue  # no token for any of its gateways (resolver logged why)
        # Every gateway's formatting rules, once each — the agent writes for
        # all of them at once.
        hints = [h.prompt_hint for h in handles.values() if h.prompt_hint]
        profiles.set_hint(spec.name, "\n\n".join(dict.fromkeys(hints)))
        # must precede profiles.build (reads caps/env); each gateway's caps are
        # kept by its name, the agent's allowlist is what any of them can serve.
        for kind, handle in handles.items():
            tools.enroll(
                spec, handle.admin, extra_caps=handle.caps, denied_caps=handle.denied_caps, gateway=kind,
            )
        if not handles:
            # Its one door is the engine's own: the capabilities a task's turn
            # may have, and nothing a platform would add.
            tools.enroll(spec, None, gateway=GATEWAY_DELEGATION)
            tools.enroll(spec, None, gateway=GATEWAY_TRUSTED_DELEGATION)
        if spec.name in engine_names:
            # Engine-owned agents (support) get the agents directory path (their
            # editable workspace) and the engine source root (read-only) so their
            # builder tools + SYSTEM.md can locate both.
            tools.add_env(
                spec.name,
                {"AGENTS_PATH": settings.agents_path, "IMPI_ROOT": str(IMPI_ROOT)},
            )
        try:
            profile = profiles.build(spec)
        except ValueError as exc:
            # The spec asks for what its runtime has not: said once, here, and
            # the agent is not started rather than run other than its profile says.
            logger.error("agent %s is not started: %s", spec.name, exc)
            continue
        unit = _build_unit(
            spec, handles, profile,
            runtime=runtime, control=control, narrow=narrow, sessions=sessions,
            interactions=interactions, sinks_by_agent=sinks_by_agent,
            inline_image_max_bytes=int(settings.inline_image_max_mb * 1024 * 1024),
            inline_image_max_pixels=int(settings.inline_image_max_megapixels * 1_000_000),
            history_max_chars=settings.history_max_chars,
            history_message_max_chars=settings.history_message_max_chars,
            # An http caller's tool activity goes to the caller's journal, a
            # chat turn's to a widget under the reply — chosen per turn by the
            # gateway the message came through.
            # A turn on a task another agent handed on records its progress for
            # the asker to ask after; a trusting agent's task shows its steps in
            # the asker's turn too, under the asked agent's name.
            # A ws turn is followed by its service through the chat client
            # (protocol 2) — no widget is drawn beside it.
            tracer=TracerByGateway(
                {
                    **({GATEWAY_HTTP: http_turns} if http_turns is not None and GATEWAY_HTTP in handles else {}),
                    GATEWAY_WS: None,
                    GATEWAY_DELEGATION: DelegationTurnTracer(trusted, turns, delegation_progress),
                    GATEWAY_TRUSTED_DELEGATION: DelegationTurnTracer(trusted, turns, delegation_progress),
                },
                default=tracer,
            ),
            turns=turns,
            captions=captions,
            posting_tools=_posting_tools(tools), tools=tools,
            file_keeper=file_keeper, received_files_of=received_files_of, telemetry=telemetry,
            telemetry_content=telemetry_content, join_running_turns=settings.join_running_turns, keying=_keying(settings),
            replica=replica, replicas=replicas, forwarder=forwarder, trusted=trusted, delegation_progress=delegation_progress,
            admission=admission, person_listing_entitlements=person_listing_entitlements,
        )
        for kind in handles:
            if kind in CONNECTION_GATEWAYS:
                # A connection the platform pushes events into is opened by one
                # engine process at a time: two replicas with one bot token would
                # each get half of every conversation. The store's lease says
                # which; with one process and a sqlite store it is always ours.
                unit.gateways[kind] = LeasedGateway(
                    unit.gateways[kind], leases, name=f"gateway:{kind}:{spec.name}", owner=instance
                )
        units.append(unit)
    return units


def build_app(settings: ImpiSettings) -> App:
    # The shared skill library: profiles resolve `registry:<name>` through it.
    library = SkillLibrary(settings.resolved_skills_path)
    user_store, engine_store = open_profile_stores(settings, library)
    engine_names = {spec.name for spec in engine_store.list()}
    profiles = CompositeProfileStore([user_store, engine_store])  # rejects duplicate names
    sessions = open_store(
        settings.store_backend, name=settings.resolved_db_name, url=settings.db_url,
        prefix=settings.db_collection_prefix,
    )

    # Resolve each agent's gateway config once, up front: it tells us which agents
    # are runnable and whether any needs the HTTP receiver — so the interaction
    # plumbing can be built complete (no post-loop finalize).
    specs = select_specs(settings, user_store, engine_store)
    # A headless agent has no gateway to resolve: no token is looked for, none is missed.
    configs = {spec.name: [] if spec.headless else resolve_gateways(settings, spec.name) for spec in specs}
    # The default gateway's config per agent, for what asks about one gateway.
    defaults = {name: (cfgs[0] if cfgs else None) for name, cfgs in configs.items()}
    # A receiver with no secret trusts every callback on arrival; a deployment
    # that needs one gets a secret minted on its first start.
    receiver_needed = needs_receiver(cfg for cfgs in configs.values() for cfg in cfgs)
    settings = ensure_receiver_secret(settings, needs_receiver=receiver_needed)
    # Where every event the engine tells goes (packages/crucible/docs/telemetry.md): the log, by
    # default, and an OTLP collector when one is named — both when both are;
    # an application with a receiver of its own passes that instead.
    trace_exporter = _trace_exporter(settings)
    receivers: list[Telemetry] = [LogTelemetry()] if settings.telemetry_log else []
    if trace_exporter is not None:
        receivers.append(trace_exporter)
    telemetry: Telemetry | None = Telemetries(*receivers) if len(receivers) > 1 else (receivers[0] if receivers else None)

    # The app owns the registry of live agent presences (agent -> AgentSink); the
    # loop fills it, the interaction collaborators read it lazily via MappingPresence.
    sinks_by_agent: dict[str, AgentSink] = {}
    presence = MappingPresence(sinks_by_agent)
    agent_user_ids: dict[str, str] = {}
    # A person's own accounts at OAuth providers. The chat client an email is
    # checked through is read when a connect finishes, by then the units are up;
    # the message a connect started from is redrawn through the dispatcher,
    # handed over below once interactivity is built.
    redraw_on_connect = RedrawOnConnect()
    connections = build_connections(
        settings, sessions, defaults,
        lambda agent: sink.chat if (sink := sinks_by_agent.get(agent)) is not None else None,
        on_connected=redraw_on_connect, telemetry=telemetry,
    )
    if connections is not None:
        report = connections_report(
            settings, connections.providers, defaults,
            tools_on=settings.tools.enabled, widgets_on=settings.integrations.enabled,
        )
        logger.info(report.line)
        for warning in report.warnings:
            logger.warning(warning)
    # Interaction plumbing: its ui_bridge feeds the runtime and its dispatcher feeds
    # the gateway factory. Holds no per-agent state.
    # Commands the engine answers itself. Each screen declares the trigger word
    # it binds to (SkillScreen.command == "skills", i.e. /skills), and a matching
    # command never reaches an agent: browsing the library and editing a profile
    # are facts and edits. SIGHUP after an edit is how the agent picks it up (the
    # same path as `impi reload`).
    screens = ScreenRegistry()
    screens.register(
        SkillScreen(
            library, settings.agents_path,
            command=settings.skills_command, reload=_signal_reload,
            lacks=lambda kind: tools_the_runtime_lacks(kind or settings.default_runtime),
        )
    )
    # Registered even when scheduling is off: the screen then says so itself.
    # Leaving it unregistered would hand /tasks to an agent, which answers about
    # a list it has no way to read.
    screens.register(
        TaskScreen(
            sessions,
            TaskAdmin(
                sessions, sessions,
                default_timezone=settings.scheduler.timezone,
                max_per_agent=settings.scheduler.max_tasks_per_agent,
                max_per_conversation=settings.scheduler.max_tasks_per_conversation,
            ),
            heartbeat=sessions,
            command=settings.tasks_command,
            scheduler_enabled=settings.scheduler.enabled,
        )
    )
    # The panel under a reply that lists the turn's tool calls. Registered
    # whenever interactivity is on, whether or not new ones are being drawn:
    # a button posted before the widget was turned off must still open.
    screens.register(TraceScreen(sessions))
    if connections is not None:
        screens.register(ConnectionsScreen(
            connections.service, owner_for=connections.owner_for,
            providers_for=connections.providers_for, command=settings.connections_command,
        ))
    # Which agents this engine actually runs — a profile with no token is not one
    # of them. It answers /command/default, so a deployment can register a slash
    # command without naming an agent in its URL.
    headless = {spec.name for spec in specs if spec.headless}
    runnable = tuple(name for name, cfgs in configs.items() if cfgs or name in headless)
    # Requests waiting on a human — a credential, a tool call. Built here
    # because the click that answers one arrives through the interaction
    # receiver, while the things that raise one are assembled further down.
    approvals = PendingApprovals() if settings.integrations.enabled else None
    # This process among the replicas sharing the store, when it is one of
    # several: a random id (in front of every click token it mints), its
    # address for the others, and the client that reaches theirs.
    replica: Replica | None = None
    forwarder: HubForwarder | None = None
    if settings.replicated:
        replica = Replica(id=secrets.token_hex(4), url=settings.replica_url)
        forwarder = HubForwarder(settings.replica_token.strip())
    elif settings.replica_url or settings.replica_token.strip():
        logger.warning(
            "REPLICA_URL and REPLICA_TOKEN must both be set; conversations are not owned or forwarded"
        )
    # What belongs to one turn (a credential a caller sent along, where the
    # turn answers), bound by the flow for the turn and read by the tool
    # server and by whatever posts for the turn. One registry for the app.
    turns = TurnRegistry()
    # The agents as they run, filled once they are built and kept by reload.
    units_by_name: dict[str, AgentUnit] = {}

    def _running_budget(agent: str) -> Budget:
        unit = units_by_name.get(agent)
        return unit.spec.budget if unit is not None else Budget()

    # Whether a person may have a turn now: one rule, asked by every flow about
    # a message and by the dispatcher about a click — the agent's budget, read
    # from the profile as it runs (a reload swaps the spec in place, and a
    # budget added then counts from then). One object for both, so a click is
    # never held to less than a message is.
    admission = BudgetAdmission(sessions, _running_budget, telemetry=telemetry)

    interactions = InteractionWiring(
        settings.integrations, sessions, presence, telemetry=telemetry, turns=turns,
        codec=MattermostCallbackCodec(), needs_receiver=receiver_needed,
        command_tokens=settings.command_tokens_for,
        agents=lambda: runnable,
        default_agent=settings.agent_name,
        agent_user_id=lambda agent: agent_user_ids.get(agent, ""),
        screens=screens,
        approvals=approvals,
        tool_max_grant_s=settings.tools.max_grant_s,
        tool_max_grant_s_by_gateway=settings.tools.max_grant_s_by_gateway,
        tool_approvers=settings.tools.approvers,
        tool_call_grant_ttl_s=settings.tools.call_grant_ttl_s,
        replica=replica, clicks=forwarder,
        stop_command=settings.stop_command,
        # A click is held to the rule a message is.
        admission=admission,
    )
    redraw_on_connect.dispatcher = interactions.dispatcher

    # One secret per conversation's process, issued here and checked by the
    # tool server: a call's session id is then a fact, not a claim the shared
    # agent token lets any process of that agent make.
    session_proofs = SessionProofBook()
    # Where files people attach land. Swept once at startup so a long-running
    # deployment doesn't accumulate them forever.
    attachments: AttachmentStore | None = None
    if settings.attachments_enabled:
        attachments = AttachmentStore(
            settings.resolved_attachments_dir, max_bytes=settings.attachment_max_bytes,
            conversation_max_bytes=settings.attachment_conversation_max_bytes,
        )
    # What each agent's process may touch: its profile and the skill library to
    # read, its files and its own scratch space to write. support is part of
    # the engine (it reads the engine's own configuration) and runs
    # unconfined unless its profile says otherwise.
    # The same lookup as the tools' (crucible.conversation_files), so the
    # confinement and a tool name one directory for a conversation.
    conversation_files_dir = conversation_files_dir_lookup(attachments, sessions)
    process_scopes = AgentProcessScopes(
        lambda name: _spec_or_none(profiles, name),
        default_level=settings.runtime_confinement,
        files_dir_for=attachments.dir_for if attachments else (lambda name: None),
        conversation_files_dir_for=conversation_files_dir,
        files_dir_env=FILES_DIR_ENV,
        skills_root=settings.resolved_skills_path,
        unconfined_by_default=frozenset(engine_names),
        network_ports=settings.confined_network_ports(),
        shared_root=settings.resolved_shared_dirs_root,
        shared_dir_env_prefix=SHARED_DIR_ENV_PREFIX,
    )
    mechanism = settings.confinement_mechanism()
    hosts = build_agent_hosts(settings, specs, attachments.dir_for if attachments else None, mechanism=mechanism)
    abi = landlock_abi()
    # Asked of the machine once, as the engine starts, by starting a sandbox.
    gvisor = GVisorState.of(mechanism) if isinstance(mechanism, GVisor) else None
    line, shared_warning = confinement_report(
        specs, defaults, engine_names, level_for=process_scopes.level_for, abi=abi,
        in_process=lambda name: name not in hosts.remote_agents, gvisor=gvisor,
    )
    if gvisor is not None:
        (logger.error if gvisor.refusal is not None else logger.info)(line)
    else:
        (logger.info if abi else logger.warning)(line)
    if shared_warning:
        logger.warning(shared_warning)
    if inside_gvisor():
        logger.warning(INSIDE_GVISOR_WARNING)
    if gvisor is not None:
        if gvisor.refusal is None:  # no sandbox, no network of one to describe
            (logger.info if gvisor.own_network else logger.warning)(
                gvisor_network_line(gvisor, settings.confined_network_ports())
            )
    else:
        network = network_line(settings.confined_network_ports(), abi)
        # A kernel that confines the files but not the network is worth a word; a
        # setting left empty is the operator's choice.
        (logger.warning if 0 < abi < NET_ABI else logger.info)(network)
    shared = shared_dirs_line(specs, settings.resolved_shared_dirs_root)
    if shared:
        logger.info(shared)
    fallback_line, fallback_warnings = fallback_lines(specs, defaults, in_container=lambda name: name in hosts.remote_agents)
    if fallback_line:
        logger.info(fallback_line)
    for fallback_warning in fallback_warnings:
        logger.warning(fallback_warning)
    acp_lines, acp_warnings = acp_runtime_reports(settings, specs, join_running_turns=settings.join_running_turns)
    for acp_line in acp_lines:
        logger.info(acp_line)
    for acp_warning in acp_warnings:
        logger.warning(acp_warning)
    registry = RegistryService(sessions)
    # One shared guard makes the rate limit a GLOBAL per-conversation bound (a
    # cascade spans agents, i.e. gateways).
    loop_guard = LoopGuard(
        max_hops=settings.agent_max_hops,
        max_agent_turns=settings.agent_rate_limit_turns,
        window_s=settings.agent_rate_window_s,
    )
    # The MCP servers the deployment declares: their pinned tools stand in the
    # registry beside the engine's own, and are called through them. The
    # servers themselves are connected when the app starts (``run``).
    mcp = McpServers(
        McpLibrary(settings.resolved_mcp_path), settings.mcp_values(), telemetry=telemetry,
        # What a server lists a person and nobody reviewed is kept with the inventory (`impi mcp seen`).
    )
    # Handing a task to another agent is a confirmed call: advertised where the
    # gate exists to confirm it. The engine opens the other agent's turn itself,
    # so whether agents answer one another's mentions does not come into it.
    delegation_on = interactions.tool_gate is not None
    tools = ToolWiring(
        settings.tools, registry=engine_tool_registry(mcp.registry_tools()), data_dir=settings.data_dir,
        interactivity_on=settings.integrations.enabled,
        files_on=settings.attachments_enabled,
        scheduler_on=settings.scheduler.enabled,
        # A tool that must be confirmed is advertised only where the gate that
        # asks exists; with interactivity off it is left out of the agent's
        # tool list rather than offered and refused on every call.
        confirmations_on=interactions.tool_gate is not None,
        delegation_on=delegation_on,
        connections_on=connections is not None,
    )
    # The same gate in front of a runtime's built-in call the profile asks
    # about, asked only where the turn's gateway carries a card — what the
    # agent's tools were enrolled with, per gateway.
    def _carries_cards(agent: str, gateway: str) -> bool:
        caps = tools.gateway_caps.get(agent, {}).get(gateway)
        return caps is None or CAP_CONFIRMATION in caps

    builtin_gate = (
        BuiltinCallGate(interactions.tool_gate, carries_cards=_carries_cards)
        if interactions.tool_gate is not None else None
    )
    profile_builder = ProfileBuilder(
        tools, engine_owned=frozenset(engine_names), model_env_for=settings.model_env_for,
        default_runtime=settings.default_runtime,
        in_container=lambda name: bool(settings.agent_host_for(name)[0]),
    )
    def _spec_of(agent: str) -> AgentSpec | None:
        try:
            return profiles.get(agent)
        except ProfileError:
            return None

    def _running_profile(agent: str) -> AgentProfile | None:
        unit = units_by_name.get(agent)
        return unit.flow.profile if unit is not None else None

    # The runtime: every driver behind one router, over one pool. Which driver
    # an agent's conversations are asked of follows the profile it runs on —
    # a reload that could not build a new one leaves it on the old — and, for
    # an agent not running, its profile as it is now; a profile to forget a
    # conversation through comes from its running unit.
    runtime = build_runtime(
        settings, session_proofs=session_proofs, session_notes=sessions, ui_bridge=interactions.ui_bridge,
        builtin_confirmation=builtin_gate,
        hosts=hosts, scopes=process_scopes, mechanism=mechanism,
        runtime_of=runtime_lookup(_spec_of, _running_profile),
        profile_of=_running_profile,
    )
    if attachments is not None:
        for spec in specs:
            # Each agent's own directory, named in its environment. It is the one
            # place an agent can both write and send from wherever its runtime
            # runs — the same path on both sides when that is another container —
            # so a skill that produces a file has somewhere to put it.
            files_dir = attachments.dir_for(spec.name)
            files_dir.mkdir(parents=True, exist_ok=True)
            tools.add_env(spec.name, {FILES_DIR_ENV: str(files_dir)})
    # The ws hub exists only when some agent lives on the "ws" gateway; client
    # services authenticate against it with their own tokens (WS_SERVICE_TOKEN__*).
    ws_hub: WsHub | None = None
    if any(cfg.kind == GATEWAY_WS for cfgs in configs.values() for cfg in cfgs):
        ws_services = settings.ws_services()
        if not ws_services:
            logger.warning(
                "ws agents configured but no client services "
                "(set WS_SERVICE_TOKEN__<NAME>) — nothing can connect to the hub"
            )
        ws_hub = WsHub(
            settings.ws_host, settings.ws_port, ws_services,
            directory=registry, attachments=attachments, keying=_keying(settings),
            # A service that follows its turns (protocol 2) answers cards
            # through the dispatcher; the deltas and folders it may be granted
            # are the operator's to say, per service.
            dispatcher=interactions.dispatcher,
            deltas=settings.ws_service_deltas(),
            roots=settings.ws_service_roots(),
        )
    # The http hub likewise: a request/turn API for programs that cannot hold a
    # socket; callers authenticate with their own tokens (HTTP_CALLER_TOKEN__*).
    # It also carries the replicas' own routes, so it runs whenever this is one
    # of several even with no http agent.
    http_hub: HttpHub | None = None
    http_agents = any(cfg.kind == GATEWAY_HTTP for cfgs in configs.values() for cfg in cfgs)
    if http_agents or replica is not None:
        http_callers = settings.http_callers()
        if http_agents and not http_callers:
            logger.warning(
                "http agents configured but no callers "
                "(set HTTP_CALLER_TOKEN__<NAME>) — nothing can reach the hub"
            )
        internal = (
            InternalRoutes(
                settings.replica_token.strip(), presence,
                dispatcher=interactions.dispatcher, attachments=attachments, keying=_keying(settings),
            )
            if replica is not None
            else None
        )
        http_hub = HttpHub(
            settings.http_host, settings.http_port, TokenCallers(http_callers, roots=settings.http_caller_roots()),
            # Cards a conversation holds outside a turn of this gateway's go in
            # the store: every replica shows them, not only the one whose turn
            # raised them.
            # The calls of a turn go in the store too, read back by token
            # after the journal is gone.
            turns=HttpTurns(cards=sessions, notices=sessions, traces=sessions if settings.tool_trace_enabled else None),
            directory=registry, attachments=attachments,
            dispatcher=interactions.dispatcher, control=runtime,
            max_wait_s=settings.http_max_wait_s,
            join_running_turns=settings.join_running_turns, keying=_keying(settings),
            # `startedSince`: which of a person's conversations the engine
            # started a turn in — a scheduled task, an event — from the inventory.
            engine_turns=engine_turns_lookup(sessions),
            routes=internal.routes if internal is not None else (),
        )
    gateway_factory = GatewayFactory(
        directory=registry, loop_guard=loop_guard, dispatcher=interactions.dispatcher,
        ws_hub=ws_hub, http_hub=http_hub, attachments=attachments, keying=_keying(settings),
    )

    # Only with a dispatcher to route the click to: with interactivity off the
    # button would be dead, and a dead control is worse than no widget.
    tracer = (
        ToolTrace(
            sessions,
            callback_url=settings.integrations.interact_url,
            retention_days=settings.tool_trace_retention_days,
            after=settings.tool_trace_after,
        )
        if settings.integrations.enabled and settings.tool_trace_enabled
        else None
    )
    # The trusted tasks in flight: the door's client posts their cards where the
    # asker is, the tracer shows their steps in the asker's turn — and records
    # what every task's turn is on, for the asker to ask after.
    trusted = TrustedLinkRegistry()
    delegation_progress = DelegationProgress()
    units = _build_units(
        specs, configs, engine_names, trusted=trusted, delegation_progress=delegation_progress,
        settings=settings, runtime=runtime, control=runtime, narrow=runtime.narrow, sessions=sessions,
        gateway_factory=gateway_factory, tools=tools, file_keeper=attachments,
        received_files_of=attachments.received_files_of if attachments is not None else None,
        telemetry=telemetry, telemetry_content=settings.telemetry_content,
        leases=sessions, instance=f"{socket.gethostname()}:{os.getpid()}",
        # Who captions a call for the person watching: the deployment's tools
        # themselves, then the runtime's own built-ins.
        captions=ChainedCaptions(*([tools.registry] if tools.registry else []), runtime_captions()),
        profiles=profile_builder, interactions=interactions, sinks_by_agent=sinks_by_agent,
        tracer=tracer, http_turns=http_hub.turns if http_hub else None, turns=turns,
        replica=replica, replicas=sessions, forwarder=forwarder, admission=admission,
        person_listing_entitlements=_person_listing_entitlements(mcp, connections, _keying(settings)),
    )
    if not units:
        raise RuntimeError("No agents with a gateway token — nothing to run")
    units_by_name.update({unit.spec.name: unit for unit in units})

    # Which directories each agent may send files from: its own profile (the
    # runtime's working directory) and its own attachments — of the conversation
    # the call is in.
    file_svc = None
    # The directories each agent may hand a file from — to the conversation
    # (send_file) or to another agent with a task (delegate): the same rule.
    file_roots = None
    if attachments is not None:
        file_roots = {
            spec.name: default_roots(spec.profile_dir, attachments.dir_for(spec.name))
            for spec in specs
        }
        file_svc = ChatFileService(
            presence, sessions, file_roots, max_bytes=settings.attachment_max_bytes, turns=turns,
            attachments_dir_of=attachments.dir_for, conversations=conversation_lookup(attachments, sessions),
        )
    # What a trust hands a specialist of the person's accounts must be a
    # provider that exists here, and one the specialist may use.
    trusting = [u.spec for u in units if any(t.connections for t in u.spec.trusted_agents)]
    if trusting:
        if connections is None:
            raise ValueError(
                f"agent {trusting[0].name}: trusted_agents hands connected accounts over, "
                "but no connections provider is configured"
            )
        connections.check_trusts(trusting)
    # Engine-started turns — a task come due, an answer to a task handed on —
    # go to the agent's sink the way a slash command does; the dispatcher reads
    # the live {agent: AgentSink} map, so it is built before the units fill it.
    dispatcher = SinkTurnDispatcher(sinks_by_agent, http=http_hub, sessions=sessions)
    # Handing a task to another agent: a turn of that agent on the task alone,
    # its answer back as a turn of the asker's, the record in the store.

    def _trust_for(asker: str, to: str) -> TrustedAgent | None:
        # The asker's profile as it is now (a reload replaces it in place).
        unit = units_by_name.get(asker)
        return unit.spec.trust_in(to) if unit is not None else None

    def _session_for(agent: str) -> str:
        unit = units_by_name.get(agent)
        return unit.spec.delegation_session if unit is not None else ""

    delegation_svc = (
        EngineDelegationService(
            presence, sessions, registry, sessions, dispatcher, DelegationChatClient,
            file_roots=file_roots, saver=attachments, max_file_bytes=settings.attachment_max_bytes, turns=turns,
            received_files_of=attachments.received_files_of if attachments is not None else None,
            attachments_dir=attachments.dir_for if attachments is not None else None,
            conversation_dir=attachments.conversation_dir if attachments is not None else None,
            trust_for=_trust_for, trusted_chat=lambda: TrustedDelegationChatClient(trusted), links=trusted,
            clock=runtime, session_for=_session_for,
            # Among replicas a task's record names the one running it, and a
            # restart here ends only the tasks of replicas whose lease lapsed.
            replica=replica.id if replica is not None else "", replicas=sessions if replica is not None else None,
            control=runtime, progress=delegation_progress,
        )
        if delegation_on else None
    )
    # Creating tasks needs only the store, so it is ready before the tool
    # server; the ticker that fires them needs the units and comes after.
    task_admin: TaskAdmin | None = None
    if settings.scheduler.enabled:
        task_admin = TaskAdmin(
            sessions, sessions,
            default_timezone=settings.scheduler.timezone,
            max_per_agent=settings.scheduler.max_tasks_per_agent,
            max_per_conversation=settings.scheduler.max_tasks_per_conversation,
        )
    if settings.agent_hosts_enabled and settings.tools.enabled:
        if settings.tool_server_host in ("127.0.0.1", "localhost", "::1"):
            logger.warning(
                "agents run in containers of their own but the tool server binds "
                "%s — they cannot reach it; set TOOL_SERVER_HOST=0.0.0.0 and "
                "TOOL_PUBLIC_URL",
                settings.tool_server_host,
            )
        elif not settings.tool_public_url:
            logger.warning(
                "TOOL_PUBLIC_URL is not set — agents in their own containers will "
                "be told to call %s, which is this container's address, not one "
                "they can resolve",
                settings.tools.server_url,
            )
    model_proxy: ModelProxy | None = None
    if settings.model_proxy_enabled:
        if connections is None:
            raise ValueError("MODEL_PROXY_ENABLED needs connections (CONNECTION_*): the proxy spends a person's connected account")
        upstreams = settings.model_proxy_upstreams()
        if not upstreams:
            logger.warning("MODEL_PROXY_ENABLED, but no MODEL_PROXY_URL__<PROVIDER> names where an account's model is called")
        model_proxy = ModelProxy(upstreams)
    # Tools get the turn's channel and last speaker (an ephemeral reply,
    # say) and its files directory, in one read of the session record.
    conversation_resolver = conversation_lookup(attachments, sessions)
    tool_access = connections.tool_access() if connections is not None else None
    tool_runner = tools.build_runner(
        directory=registry,
        interaction_svc=interactions.interaction_svc,
        file_svc=file_svc,
        confinement_mechanism=mechanism,
        # read_message: one message of the turn's conversation, through the
        # agent's own client on the gateway the conversation last spoke through.
        reader_svc=ChatMessageReader(presence, sessions),
        task_svc=task_admin,
        delegation_svc=delegation_svc,
        dotenv_path=settings.dotenv_path,
        conversation_resolver=conversation_resolver,
        received_files_for=attachments.received_files_for if attachments is not None else None,
        stash_for=attachments.stash_for if attachments is not None else None,
        telemetry=telemetry, telemetry_content=settings.telemetry_content,
        connections=tool_access,
        tool_gate=interactions.tool_gate,
        builtin_confirmation=builtin_gate,
        # While the gate waits for a person, the turn's timeout waits too.
        clock=runtime,
        turns=turns,
    )
    tool_server = (
        tools.build_server(
            tool_runner, session_proofs=session_proofs, model_proxy=model_proxy,
            turns=turns, conversation_resolver=conversation_resolver, connections=tool_access,
        )
        if tool_runner is not None else None
    )
    # Scheduled work. Built after the units, because its dispatcher reads the
    # live {agent: AgentSink} map and its prompt runner the units' profiles.
    scheduler: Scheduler | None = None
    if settings.scheduler.enabled:

        def _profile_of(agent: str) -> AgentProfile | None:
            unit = units_by_name.get(agent)
            # The flow's own profile, so a hot-reload applies to the next
            # memoryless run too.
            return unit.flow.profile if unit else None

        owns: Callable[[TaskRecord], Awaitable[bool]] | None = None
        if replica is not None:
            me = replica.id

            # A task runs where its conversation lives: a free or lapsed
            # conversation is taken, a live replica's is left to it.
            async def _claim_conversation_for(task: TaskRecord) -> bool:
                owner = await sessions.claim_conversation(task.agent, task.conversation_id, me)
                return owner.replica == me

            owns = _claim_conversation_for

        scheduler = Scheduler(
            sessions, telemetry=telemetry,
            dispatcher=dispatcher,
            prompts=RuntimePromptRunner(runtime, _profile_of),
            notifier=PresenceNotifier(presence),
            owns=owns, replica=replica, replicas=sessions if replica is not None else None,
            tick_s=settings.scheduler.tick_s,
            startup_grace_s=settings.scheduler.startup_grace_s,
            run_deadline_s=settings.scheduler.run_deadline_s,
            max_concurrent=settings.scheduler.max_concurrent,
            max_failures=settings.scheduler.max_failures,
            retention_days=settings.scheduler.task_retention_days,
            version=_engine_version(),
        )

    reloader = ProfileReloader(
        profiles=profiles,
        runtime=runtime,
        registry=registry,
        units=units,
        build_profile=profile_builder.build,
    )

    logger.info(
        "app built: agents=[%s], mm=%s, data=%s, tools=%s, widgets=%s, ws=%s, http=%s, "
        "scheduler=%s",
        ", ".join(u.spec.name for u in units),
        settings.mattermost_url,
        settings.data_dir,
        "on" if tool_server else "off",
        "on" if interactions.receiver else "off",
        f"on:{settings.ws_port}" if ws_hub else "off",
        f"on:{settings.http_port}" if http_hub else "off",
        f"on:{settings.scheduler.tick_s:.0f}s" if scheduler else "off",
    )
    if replica is not None:
        logger.info("replica %s at %s: conversations are owned and forwarded", replica.id, replica.url)
    return App(
        settings=settings,
        runtime=runtime,
        sessions=sessions,
        registry=registry,
        units=units,
        tool_runner=tool_runner,
        tool_server=tool_server,
        integrations=interactions.receiver,
        reloader=reloader,
        screens=screens,
        ws_hub=ws_hub,
        http_hub=http_hub,
        scheduler=scheduler,
        tracer=tracer,
        auth_refresher=auth_refresher(settings),
        connections=connections,
        agent_user_ids=agent_user_ids,
        tools=tools,
        sinks_by_agent=sinks_by_agent,
        heartbeat=ReplicaHeartbeat(sessions, replica) if replica is not None else None,
        forwarder=forwarder,
        mcp_servers=mcp if mcp.servers else None,
        telemetry=telemetry,
        trace_exporter=trace_exporter,
        control=runtime,
        attachments=attachments,
        delegation=delegation_svc,
    )


def _person_listing_entitlements(
    mcp: McpServers, connections: ConnectedAccounts | None, keying: ConversationKey,
) -> Callable[[SpecLookup], EntitlementSource] | None:
    """What gives an agent's conversations the tools a server lists to their
    person, for a deployment that declares such a server (``list_as: person``)
    and has accounts to list as; None for any other, which asks nothing. Made
    per agent, over the lookup of its profile as it is at the turn."""
    if connections is None or not any(server.listed_by_person for server in mcp.servers):
        return None
    return lambda spec_of: PersonListingEntitlements(
        mcp, spec_of, connections.person_access, one_persons=keying.one_persons,
    )


def _apply_mcp_check(tools: ToolWiring, report: CheckReport) -> None:
    """What a check of the MCP servers found, applied to what the agents are
    shown: tools pinned since the start join, withdrawn tools go from every
    allowlist and manifest, tools a review handed back return, moved
    definitions reach the manifests."""
    tools.add_tools(report.added_tools)
    tools.withdraw(report.withdrawn_tools)
    tools.restore(report.restored_tools)
    if report.refreshed:
        tools.refresh_manifests()


async def _reload(app: App, identities: dict[str, AgentIdentity]) -> None:
    """``impi reload``: the MCP servers are checked against their snapshots as
    the operator left them on disk — a refreshed snapshot is adopted, a server
    reviewed back in is handed back — and then every profile is re-read."""
    if app.mcp_servers is not None and app.tools is not None:
        _apply_mcp_check(app.tools, await app.mcp_servers.recheck(reviewed=True))
    await app.reloader.reload(identities)


async def _supervise(
    name: str, run_loop: Callable[[], Awaitable[None]], *, sleep=asyncio.sleep
) -> None:
    """Keep one long-running loop alive without letting its failures reach the
    others — an agent's WS connection, or the scheduler's tick. A clean return
    (a disconnect) ends it; any crash is logged and retried with capped
    exponential backoff + jitter, so one flaky loop never takes the whole engine
    down. ``sleep`` is injectable for tests."""
    backoff = 1.0
    while True:
        try:
            await run_loop()
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            delay = backoff + random.uniform(0, backoff)
            logger.exception("%s crashed; restarting in %.0fs", name, delay)
            await sleep(delay)
            backoff = min(backoff * 2, 60.0)


def stop_on_sigterm(task: asyncio.Task | None = None) -> None:
    """Make SIGTERM cancel ``task`` (the current one by default) and nothing
    else. Raising KeyboardInterrupt from a signal handler — the old way — made
    ``asyncio.run`` cancel every task at once on the way out, so a shutdown that
    meant to wait for running turns found none left to wait for."""
    target = task or asyncio.current_task()
    if target is None:
        raise RuntimeError("stop_on_sigterm needs a running task")
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, target.cancel)


async def run(settings: ImpiSettings) -> None:
    app = build_app(settings)
    if settings.tool_trace_enabled:
        # Old traces go at boot, not on a timer (the attachment sweep is the
        # loop below) — the http journal's records as much as the widget's.
        await sweep_traces(app.sessions, retention_days=settings.tool_trace_retention_days)
    if settings.usage_retention_days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=settings.usage_retention_days)
        gone = await app.sessions.prune_usage(before=cutoff.isoformat(timespec="seconds"))
        if gone:
            logger.info("forgot %d turn cost(s) older than %d days", gone, settings.usage_retention_days)
    if settings.processed_posts_retention_days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=settings.processed_posts_retention_days)
        forgotten = await app.sessions.prune_processed(before=cutoff.isoformat(timespec="seconds"))
        if forgotten:
            logger.info("forgot %d answered message(s) older than %d days", forgotten,
                        settings.processed_posts_retention_days)
    prepare_runtime_files(settings)
    # A forgotten conversation's memory goes the way its runtime forgets it.
    await prepare_runtime_storage(
        settings, app.sessions, attachments=app.attachments, forget=app.control.reset if app.control else None,
    )
    app.runtime.start()
    if app.mcp_servers is not None and app.tools is not None:
        # Before the tool server and the gateways: a tool whose definition is
        # no longer the one reviewed is withdrawn before any process reads a
        # manifest or a model is shown it; a trusted server's moved definitions
        # reach the manifests the same way.
        report = await app.mcp_servers.start()
        _apply_mcp_check(app.tools, report)
        for server in app.mcp_servers.servers:
            if server.listed_by_person and server.name in report.unpinned:
                # The library says a person's connection takes the snapshot;
                # the command that does it is this application's.
                logger.error("mcp %s: take its snapshot with `impi mcp refresh %s --as <user id>`", server.name, server.name)
        logger.info(
            "mcp: %s",
            ", ".join(
                f"{s.name}({len([t for t in app.mcp_servers.tools() if t.server.name == s.name])} tools, {s.trust}"
                f"{', unreachable' if s.name in report.unreachable else ''}"
                f"{', withdrawn' if s.name in report.withdrawn else ''})"
                for s in app.mcp_servers.servers
            ),
        )
    if app.tool_server is not None:
        # Up before the gateways: a pi turn may call a tool the moment it starts.
        await app.tool_server.start()
    if app.integrations is not None:
        await app.integrations.start()
    if app.ws_hub is not None:
        await app.ws_hub.start()
    if app.http_hub is not None:
        await app.http_hub.start()
    if app.connections is not None:
        await app.connections.callback.start()
    if app.heartbeat is not None:
        # Alive before anything reaches us: a forwarded turn finds our lease.
        await app.heartbeat.beat()
    try:
        identities = {}
        for unit in app.units:
            # Each gateway is the authority on who we are on its platform; the
            # flow needs every one to keep our own posts out of replayed
            # history. The default gateway's identity is the agent's for the
            # directory.
            for kind, gateway in unit.gateways.items():
                identity = await gateway.login()
                unit.flow.add_identity(identity.user_id)
                if unit.spec.name not in identities:
                    identities[unit.spec.name] = identity
                    app.agent_user_ids[unit.spec.name] = identity.user_id
        await app.registry.sync([unit.spec for unit in app.units], identities)
        if app.delegation is not None:
            # A task that was running when the last process stopped is ended
            # and its asker told — once the agents are here to be told.
            await app.delegation.recover()
        # SIGHUP → hot-reload agent profiles (`make reload`). Deliberate and
        # human-triggered: the operator reviews/updates the agents directory first,
        # then signals. Installed after login so `identities` is populated.
        asyncio.get_running_loop().add_signal_handler(
            signal.SIGHUP,
            lambda: asyncio.create_task(_reload(app, identities)),
        )
        # SIGTERM (`make stop`, a container runtime, Kubernetes) ends THIS task
        # only, so the finally below runs while every other task — the turns in
        # flight — is still alive, which is what lets the http hub drain. The
        # same shutdown Ctrl+C gets, since asyncio.run cancels the main task on
        # SIGINT too.
        stop_on_sigterm()
        # N supervised WS loops in one process, plus the scheduler's tick — each
        # isolated from the others. The scheduler goes here rather than into a
        # detached task on purpose: a background task whose exception nobody
        # observes is exactly how a timer dies unnoticed.
        loops = [
            _supervise(f"gateway {unit.spec.name}/{kind}", gateway.run)
            for unit in app.units for kind, gateway in unit.gateways.items()
        ]
        if app.scheduler is not None:
            loops.append(_supervise("scheduler", app.scheduler.run))
        if app.auth_refresher is not None:
            loops.append(_supervise("runtime login refresh", app.auth_refresher.run))
        if app.heartbeat is not None:
            loops.append(_supervise("replica heartbeat", app.heartbeat.run))
            if app.delegation is not None:
                # A replica that dies mid-task leaves it running in the store
                # until its lease lapses: looked for as often as leases last.
                delegation = app.delegation
                loops.append(_supervise("lost tasks", lambda: delegation.run_recovery(LEASE_TTL_S)))
        if app.attachments is not None and settings.attachment_retention_days > 0:
            attachments, sessions = app.attachments, app.sessions
            loops.append(_supervise("attachment sweep", lambda: run_attachment_sweeps(
                attachments, sessions, days=settings.attachment_retention_days,
            )))
        if app.mcp_servers is not None and app.tools is not None:
            mcp, tools = app.mcp_servers, app.tools
            loops.append(_supervise(
                "mcp recheck", lambda: mcp.run(settings.mcp_recheck_s, lambda report: _apply_mcp_check(tools, report))
            ))
        if app.telemetry is not None and settings.telemetry_state_s > 0:
            told, control = app.telemetry, app.control
            turns = app.http_hub.turns if app.http_hub is not None else None
            loops.append(_supervise("telemetry state", lambda: tell_engine_state(
                told, control=control, agents=lambda: len(app.units),
                http_turns_active=turns.active_count if turns is not None else (lambda: 0),
                interval_s=settings.telemetry_state_s,
            )))
        await asyncio.gather(*loops)
    finally:
        if app.heartbeat is not None:
            # Its loop was cancelled with us and let the lease go: the others
            # take our conversations from here on. Stopped so it never beats again.
            app.heartbeat.stop()
        if app.forwarder is not None:
            await app.forwarder.aclose()
        if app.scheduler is not None:
            # Before the gateways: a run still in flight needs somewhere to post
            # its outcome, and wants its row closed rather than reclaimed later.
            await app.scheduler.stop(drain_s=settings.scheduler.drain_s)
        if app.delegation is not None:
            await app.delegation.aclose()
        if app.trace_exporter is not None:
            # What the last turns told is still queued; shipped before the exit.
            await asyncio.to_thread(app.trace_exporter.close)
        if app.ws_hub is not None:
            await app.ws_hub.stop()
        if app.http_hub is not None:
            # Stop taking new turns, let the running ones finish, then close.
            app.http_hub.drain()
            if not await app.http_hub.idle(settings.http_drain_s):
                logger.warning("http hub: turns still running after %.0fs; closing anyway",
                               settings.http_drain_s)
            await app.http_hub.stop()
        if app.connections is not None:
            await app.connections.callback.stop()
        if app.integrations is not None:
            await app.integrations.stop()
        if app.tool_server is not None:
            await app.tool_server.stop()
        if app.tools is not None and app.tools.registry is not None:
            await app.tools.registry.aclose()  # run_python's workers
        if app.mcp_servers is not None:
            await app.mcp_servers.stop()
        for unit in app.units:
            for gateway in unit.gateways.values():
                await gateway.stop()
        await app.runtime.close()
        await app.sessions.close()
