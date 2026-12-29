# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ToolWiring: an application's per-agent tool bookkeeping, the tool runner and
the tool server, assembled from a ``ToolSettings`` config.

``enroll`` mints each agent's auth token, records its admin client and capability
set, gates its declared tools, and stores its stable tool env. ``profile_env``
(re)writes an agent's manifest and returns its profile env — called at boot and on
every hot-reload, so ``caps`` and ``envs`` stay live. ``session_env`` does the
same for one conversation entitled to less than its agent: a manifest of its
own and an allowlist of its own that the runner checks beside the agent's. A
no-op shell when tools are disabled (``registry`` is None).

A convenience for composition roots; an app may wire the registry, runner and server by hand.
"""

import logging
import secrets
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path

from crucible.approvals.ports import ToolApproving
from crucible.config import ToolSettings
from crucible.confinement import Mechanism
from crucible.model_proxy import ModelProxy, model_proxy_env
from crucible.ports.agent import AgentSpec, BuiltinConfirmation, TurnClock
from crucible.ports.attachments import ReceivedFiles
from crucible.ports.chat.admin import ChatAdmin
from crucible.ports.chat.directory import AgentDirectory
from crucible.ports.chat.files import FileService
from crucible.ports.chat.gateway import GATEWAY_DELEGATION, GATEWAY_TRUSTED_DELEGATION
from crucible.ports.chat.interactions import InteractionService
from crucible.ports.chat.reading import MessageReader
from crucible.ports.connections import ConnectionAccessFactory
from crucible.ports.conversation import ConversationResolver
from crucible.ports.delegation import DelegationService
from crucible.ports.stash import Stash
from crucible.ports.tasks import TaskService
from crucible.ports.telemetry import CONTENT_NONE, Telemetry
from crucible.ports.tool_policy import ToolCallPolicy
from crucible.ports.tool_service import ToolDoor
from crucible.ports.turn import TurnScopes
from crucible.tool_manifests import (
    DEFERRED_ENV,
    MANIFEST_ENV,
    MCP_SERVER_TOOLS,
    manifest_path,
    manifests_dir,
)
from crucible.tools.base import (
    CAP_CHAT_ADMIN,
    CAP_CONFIRMATION,
    CAP_CONNECTIONS,
    CAP_DELEGATION,
    CAP_EPHEMERAL,
    CAP_FILES,
    CAP_FORMS,
    CAP_READ_LATER,
    CAP_SCHEDULER,
    CAP_WIDGETS,
    Tool,
)
from crucible.tools.proofs import SessionProofBook
from crucible.tools.registry import ToolRegistry
from crucible.tools.runner import ToolRunner, conversation_tools
from crucible.tools.server import ToolServer

logger = logging.getLogger(__name__)

# The one thing every agent's process is told about itself, whatever else it
# gets. It is a fact, not a credential: programs an agent runs use it to pick a
# per-agent file or to say who they are running as, and anything that must be
# *proved* is proved by a token or a certificate instead. Part of the engine's
# public surface to whatever runs inside an agent, so it does not change lightly.
AGENT_NAME_ENV = "AGENT_NAME"
# How a process reaches the HTTP door: where it is and the agent's token for
# it — with the manifest it reads the tools from and the names held back,
# these are the door's variables. A runtime whose driver hands it the door
# another way — as an MCP server the session is told about — is started
# without them (``without_door``).
URL_ENV = "TOOL_URL"
TOKEN_ENV = "TOOL_TOKEN"
DOOR_ENV = frozenset({URL_ENV, TOKEN_ENV, MANIFEST_ENV, DEFERRED_ENV})


def without_door(env: Mapping[str, str] | None) -> dict[str, str] | None:
    """``env`` for a process that does not call the HTTP door: the door's own
    variables left out, the rest — a directory, a model key — kept. None stays
    None (no tools at all)."""
    if env is None:
        return None
    return {name: value for name, value in env.items() if name not in DOOR_ENV}


def _gate_tools(
    registry: ToolRegistry, tools: tuple[str, ...], caps: frozenset[str],
    withdrawn: Collection[str] = (),
) -> tuple[tuple[str, ...], dict[str, frozenset[str]]]:
    """Split an agent's declared tools into (advertised, {dropped: missing caps}).
    A typed tool is dropped when the agent's gateway/config doesn't provide a
    capability it requires (e.g. a channel-admin tool on a Slack agent), or when
    it must be confirmed and nobody is wired to confirm it. Names that aren't
    typed tools (the runtime's own builtins, e.g. ``read``) are ignored here."""
    kept: list[str] = []
    dropped: dict[str, frozenset[str]] = {}
    for name in declared(registry, tools):
        tool = registry.get(name)
        if tool is None or name in withdrawn:
            continue
        missing = tool.requires - caps
        if tool.requires_confirmation and CAP_CONFIRMATION not in caps:
            missing = missing | {CAP_CONFIRMATION}
        if missing:
            dropped[name] = missing
        else:
            kept.append(name)
    return tuple(kept), dropped


def declared(registry: ToolRegistry, tools: tuple[str, ...]) -> tuple[str, ...]:
    """The declared tools by name: an entry ``mcp__<server>__*`` stands for
    every registry tool whose name starts with ``mcp__<server>__`` (an MCP
    server's pinned tools), each once, in declared order."""
    names: list[str] = []
    for entry in tools:
        if MCP_SERVER_TOOLS.match(entry):
            prefix = entry[:-1]
            names += [n for n in registry.names() if n.startswith(prefix) and n not in names]
        elif entry not in names:
            names.append(entry)
    return tuple(names)


# What a turn opened for a task another agent handed on may not do, whoever
# the agent is: it runs for no person who could click, confirm, be told
# privately or be acted for, and in a conversation that is nobody's to send
# a file into, schedule in, or hand on from again — the person who read the
# card is behind the asker's conversation, not this one. What is left is the
# agent's own tools that need none of that; ``runtime.tools_by_gateway`` with
# ``delegation`` narrows further.
DELEGATED_TURN_DENIED = frozenset({
    CAP_WIDGETS, CAP_FORMS, CAP_EPHEMERAL, CAP_CHAT_ADMIN, CAP_FILES, CAP_SCHEDULER,
    CAP_CONNECTIONS, CAP_CONFIRMATION, CAP_DELEGATION, CAP_READ_LATER,
})
# A task from an agent that trusts the asked one runs as the person, with the
# person there to confirm (the card goes to the asker's conversation) and the
# person's connected accounts when the trust says so: those two stay. Nothing
# else does — the turn still has no conversation of anybody's to post into.
TRUSTED_TURN_DENIED = DELEGATED_TURN_DENIED - {CAP_CONFIRMATION, CAP_CONNECTIONS}


class ToolWiring:
    def __init__(
        self, tools: ToolSettings, *, registry: ToolRegistry | None = None, data_dir: str,
        interactivity_on: bool, files_on: bool = False, scheduler_on: bool = False,
        confirmations_on: bool = False, connections_on: bool = False,
        delegation_on: bool = False,
    ) -> None:
        self._tools = tools
        # The tools this deployment offers, as the composition root listed them
        # (``build_registry``). With tools off there is no registry to hold.
        if tools.enabled and registry is None:
            raise ValueError("ToolWiring: tools are enabled but no registry was given")
        self.registry = registry if tools.enabled else None
        self.manifests_dir = manifests_dir(data_dir)
        self.tokens: dict[str, str] = {}  # token -> agent name (tool server gate)
        self.admins: dict[str, ChatAdmin] = {}  # agent -> its default gateway's admin client
        # The same, by gateway: what a call may do depends on the gateway the
        # conversation is in, not on the best of the agent's gateways.
        self.gateway_admins: dict[str, dict[str, ChatAdmin | None]] = {}
        self.gateway_caps: dict[str, dict[str, frozenset[str]]] = {}
        self._token_of: dict[str, str] = {}  # agent -> its one tool token
        self.allowlists: dict[str, frozenset[str]] = {}  # agent -> tools it may call
        # agent -> the built-ins of its runtime a person is asked about before
        # each call (``AgentSpec.builtins_to_confirm``): what the confirm route asks about.
        self.builtins_to_confirm: dict[str, frozenset[str]] = {}
        # A conversation entitled to less than its agent: runtime session id ->
        # the tools it may call, out of the agent's. The runner checks it as a
        # second check behind the agent's; a session with no entry has the
        # agent's whole allowlist.
        self.session_allowlists: dict[str, frozenset[str]] = {}
        self.envs: dict[str, dict[str, str]] = {}  # agent -> tool env (stable across reloads)
        # Tools taken away for the life of the process (an MCP server's whose
        # definitions are no longer the reviewed ones): a reload re-gates from
        # the profile and must not hand them back.
        self.withdrawn: set[str] = set()
        self._specs: dict[str, AgentSpec] = {}  # each enrolled agent's profile, to advertise from again
        self.caps: dict[str, frozenset[str]] = {}  # agent -> capability set
        # Widgets/forms exist iff the integrations receiver is on; chat_admin only on
        # gateways that provide it (Mattermost, not Slack) — added per agent in enroll.
        # Files are a deployment-wide switch (a store + a directory), not a
        # gateway trait — every transport can carry one. Confirmations too: a
        # gate is one object for the whole server, so either every agent can
        # have a tool confirmed or none can — and ``build_server`` checks that
        # the gate promised here is the gate actually handed over.
        self._confirmations_on = confirmations_on
        # The same for connected accounts: tools that act as the person are
        # advertised only where build_server is handed the connections.
        self._connections_on = connections_on
        # And for handing a task to another agent: advertised only where
        # build_server is handed the service that posts it.
        self._delegation_on = delegation_on
        self.base_caps = (
            (frozenset({CAP_WIDGETS, CAP_FORMS}) if interactivity_on else frozenset())
            | (frozenset({CAP_FILES}) if files_on else frozenset())
            | (frozenset({CAP_SCHEDULER}) if scheduler_on else frozenset())
            | (frozenset({CAP_CONFIRMATION}) if confirmations_on else frozenset())
            | (frozenset({CAP_CONNECTIONS}) if connections_on else frozenset())
            | (frozenset({CAP_DELEGATION}) if delegation_on else frozenset())
            # Every gateway has it unless its handle denies it (``mcp`` does).
            | frozenset({CAP_READ_LATER})
        )

    @property
    def enabled(self) -> bool:
        return self.registry is not None

    def enroll(
        self, spec: AgentSpec, admin: ChatAdmin | None,
        *, extra_caps: frozenset[str] = frozenset(),
        denied_caps: frozenset[str] = frozenset(),
        gateway: str = "",
    ) -> None:
        """Enrol an agent on one of its gateways; called once per gateway. The
        token and the env are the agent's, minted on the first call; the admin
        client and the capability set are the gateway's, kept by its name, and
        the agent's allowlist is what ANY of its gateways can serve — the
        runner checks the conversation's own gateway when a call comes."""
        # Its own name, whether or not it has typed tools: any program an agent
        # runs may need to know which agent it is running as — to pick a
        # per-agent file, to say so in a log, to present the right identity to
        # something outside. Naming yourself is not proof of anything, and
        # nothing here treats it as such.
        self.add_env(spec.name, {AGENT_NAME_ENV: spec.name})
        if self.registry is None:
            return
        token = self._token_of.get(spec.name)
        if token is None:
            token = self._token_of[spec.name] = secrets.token_hex(16)
            self.tokens[token] = spec.name
        if admin is not None:
            self.admins.setdefault(spec.name, admin)
        # The gateway's own admin client, None when it has none: a conversation
        # on Slack gets no channel administration even though Mattermost's is
        # in the same process.
        self.gateway_admins.setdefault(spec.name, {})[gateway] = admin
        self._specs[spec.name] = spec
        self.builtins_to_confirm[spec.name] = frozenset(spec.builtins_to_confirm)
        # base (widgets/forms) + chat-admin if this gateway has an admin client +
        # whatever extra capabilities its kind advertises (e.g. ephemeral)...
        # minus what the gateway cannot honour however the deployment is set
        # (a fire-and-forget widget on a transport nobody can click back from).
        if gateway == GATEWAY_DELEGATION:
            # The engine's own door: what a task's turn may not have is the
            # door's rule, not the caller's to know.
            denied_caps = denied_caps | DELEGATED_TURN_DENIED
        elif gateway == GATEWAY_TRUSTED_DELEGATION:
            denied_caps = denied_caps | TRUSTED_TURN_DENIED
        caps = (
            self.base_caps
            | (frozenset({CAP_CHAT_ADMIN}) if admin is not None else frozenset())
            | extra_caps
        ) - denied_caps
        self.gateway_caps.setdefault(spec.name, {})[gateway] = caps
        # Every agent can be handed a task, through the engine's own door: the
        # conversation such a turn runs in has the capabilities a task's turn
        # may have, whatever the agent's platforms give its other conversations.
        self.gateway_caps[spec.name].setdefault(GATEWAY_DELEGATION, self.base_caps - DELEGATED_TURN_DENIED)
        self.gateway_admins[spec.name].setdefault(GATEWAY_DELEGATION, None)
        self.gateway_caps[spec.name].setdefault(GATEWAY_TRUSTED_DELEGATION, self.base_caps - TRUSTED_TURN_DENIED)
        self.gateway_admins[spec.name].setdefault(GATEWAY_TRUSTED_DELEGATION, None)
        # The agent's own set is what any of its gateways can serve.
        self.caps[spec.name] = self.caps.get(spec.name, frozenset()) | caps
        advertised, dropped = _gate_tools(self.registry, spec.tools, self.caps[spec.name], self.withdrawn)
        for name, missing in dropped.items():
            logger.info(
                "agent %s: tool %r not advertised — none of its gateways has %s",
                spec.name, name, ", ".join(sorted(missing)),
            )
        self.allowlists[spec.name] = frozenset(advertised)
        self.add_env(spec.name, {URL_ENV: self._tools.server_url, TOKEN_ENV: token})

    def withdraw(self, names: Collection[str]) -> None:
        """Take tools away from every agent that had them and rewrite the
        manifests: for a tool whose definition is no longer the one reviewed.
        Before any process reads a manifest, so nothing is told twice."""
        if self.registry is None or not names:
            return
        gone = set(names)
        self.withdrawn |= gone
        for agent, allowed in list(self.allowlists.items()):
            if allowed & gone:
                kept = tuple(n for n in self.registry.names() if n in allowed - gone)
                self.allowlists[agent] = frozenset(kept)
                self.registry.write_manifest(self.manifests_dir, agent, kept)

    def restore(self, names: Collection[str]) -> None:
        """Hand back tools ``withdraw`` took — a review pinned them again — to
        every agent whose profile names them, allowlists and manifests both."""
        if self.registry is None or not names:
            return
        self.withdrawn -= set(names)
        for spec in self._specs.values():
            self._advertise(spec)

    def add_tools(self, tools: Collection[Tool]) -> None:
        """Take tools that came to be while the engine runs — an MCP server's,
        pinned since the registry was built — and show them to every agent
        whose profile names them, by name or as their server's tools whole."""
        if self.registry is None or not tools:
            return
        for tool in tools:
            self.registry.add(tool)
        for spec in self._specs.values():
            self._advertise(spec)

    def refresh_manifests(self) -> None:
        """Rewrite every enrolled agent's manifest from the registry as it is
        now: for a tool whose definition moved (a trusted MCP server's)."""
        if self.registry is None:
            return
        for agent, allowed in self.allowlists.items():
            self.registry.write_manifest(
                self.manifests_dir, agent, tuple(n for n in self.registry.names() if n in allowed)
            )

    def add_env(self, name: str, env: dict[str, str]) -> None:
        # Extra tool env that must apply even with tools disabled (engine agents);
        # separate from enroll's typed-tool half, which is skipped when the
        # registry is off.
        self.envs.setdefault(name, {}).update(env)

    def door(self, agent: str) -> ToolDoor | None:
        """The HTTP door as ``agent``'s processes reach it — for a runtime
        handed it some other way than its environment (an MCP server named on
        its connection). None when tools are off or the agent is not enrolled."""
        token = self._token_of.get(agent)
        if self.registry is None or token is None:
            return None
        return ToolDoor(url=self._tools.server_url, token=token)

    def profile_env(self, spec: AgentSpec) -> dict[str, str] | None:
        if self.registry is None:
            # No typed tools, but add_env's contract is that its keys survive
            # that: an engine agent is told where the engine lives whether or
            # not it can call a tool.
            extra = self.envs.get(spec.name)
            return dict(extra) if extra else None
        # Manifest re-derived here so a hot-reload re-filters the advertised tools.
        self._specs[spec.name] = spec
        self.builtins_to_confirm[spec.name] = frozenset(spec.builtins_to_confirm)
        return {**self.envs[spec.name], MANIFEST_ENV: str(self._advertise(spec))}

    def _advertise(self, spec: AgentSpec) -> Path:
        """Write what the agent is shown — its allowlist and manifest — from its
        profile as the registry stands now; returns the manifest's path. The runner's gate must move with the manifest: the tool
        runner holds the mapping by reference, so a tool added to a profile and
        hot-reloaded is advertised AND callable, instead of being answered with
        403 until the next restart."""
        assert self.registry is not None
        advertised, _ = _gate_tools(
            self.registry, spec.tools, self.caps.get(spec.name, frozenset()), self.withdrawn
        )
        self.allowlists[spec.name] = frozenset(advertised)
        return self.registry.write_manifest(self.manifests_dir, spec.name, advertised)

    def conversation_tools(self, agent: str, runtime_session_id: str) -> frozenset[str]:
        """The tools the conversation may call as it stands — its own set,
        written when its turn's profile was built, or its agent's — by the
        rule the runner serves calls by."""
        return conversation_tools(self.allowlists, self.session_allowlists, agent, runtime_session_id)

    def model_proxy_route(self, connection: str, provider: str) -> dict[str, str] | None:
        """What a conversation's process is started with to call ``provider``'s
        models through the tool server's model proxy, on the person's account
        at ``connection`` (``crucible.model_proxy``); None when the proxy is
        off, or there is no tool server to carry it — such a model cannot run."""
        if self.registry is None or not self._tools.model_proxy_enabled:
            return None
        return model_proxy_env(self._tools.server_url, connection, provider)

    def session_env(
        self, agent: str, runtime_session_id: str, tools: Collection[str] | None, *, gateway: str = "",
    ) -> dict[str, str] | None:
        """The tool env of one conversation's process: ``tools`` is what the
        conversation is entitled to, out of what its agent advertises (a name
        the agent does not have is ignored, so the agent's manifest is the
        ceiling; ``mcp__<server>__*`` stands for the server's tools as it does
        in a profile). The conversation gets a manifest of its own and an entry in
        ``session_allowlists`` that the server enforces from now on. None
        means the agent's own: the entry goes, and the env points at the
        agent's manifest — unless the conversation's ``gateway`` cannot carry
        out all of it (a capability a tool requires, a card to confirm it):
        the tools it cannot are left out of what the conversation is told of,
        by the rule the agent's own list is built by. Called before every turn,
        so the entry always says what the conversation's current turn may do."""
        if self.registry is None:
            extra = self.envs.get(agent)
            return dict(extra) if extra else None
        ceiling = self.allowlists.get(agent, frozenset())
        caps = self.gateway_caps.get(agent, {}).get(gateway)
        if caps is not None and caps != self.caps.get(agent):
            # Only what this gateway can serve, of what the agent advertises.
            ceiling = frozenset(_gate_tools(self.registry, tuple(ceiling), caps, self.withdrawn)[0])
        if tools is None and ceiling == self.allowlists.get(agent, frozenset()):
            self.session_allowlists.pop(runtime_session_id, None)
            return {**self.envs[agent], MANIFEST_ENV: str(manifest_path(self.manifests_dir, agent))}
        # A conversation's set may name a server's tools whole, as a profile does.
        named = tuple(ceiling) if tools is None else tuple(tools)
        allowed = tuple(name for name in declared(self.registry, named) if name in ceiling)
        self.session_allowlists[runtime_session_id] = frozenset(allowed)
        path = self.registry.write_session_manifest(
            self.manifests_dir, agent, runtime_session_id, allowed
        )
        return {**self.envs[agent], MANIFEST_ENV: str(path)}

    def build_runner(
        self,
        *,
        directory: AgentDirectory,
        interaction_svc: InteractionService | None,
        file_svc: FileService | None = None,
        confinement_mechanism: Mechanism | None = None,
        reader_svc: MessageReader | None = None,
        task_svc: TaskService | None = None,
        delegation_svc: DelegationService | None = None,
        dotenv_path: str,
        conversation_resolver: ConversationResolver | None = None,
        received_files_for: Callable[[Path], ReceivedFiles] | None = None,
        stash_for: Callable[[Path], Stash] | None = None,
        connections: ConnectionAccessFactory | None = None,
        tool_gate: ToolApproving | None = None,
        builtin_confirmation: BuiltinConfirmation | None = None,
        clock: TurnClock | None = None,
        turns: TurnScopes | None = None,
        telemetry: Telemetry | None = None,
        telemetry_content: str = CONTENT_NONE,
        call_policies: Sequence[ToolCallPolicy] = (),
    ) -> ToolRunner | None:
        """The engine's tool service over this wiring's registry and live
        allowlists; None when tools are disabled. The door (``build_server``)
        is built over it."""
        if self.registry is None:
            return None
        # The capability advertised the tools; the gate is what answers for them.
        # Promising one without the other is a composition error, and an error
        # at startup beats a tool that is advertised and refused on every call.
        if self._confirmations_on and tool_gate is None:
            raise ValueError(
                "ToolWiring(confirmations_on=True) advertised confirmed tools, "
                "but build_runner() was given no tool_gate to confirm them with"
            )
        if tool_gate is not None and not self._confirmations_on:
            raise ValueError(
                "build_runner() was given a tool_gate, but ToolWiring was built "
                "with confirmations_on=False, so no confirmed tool is advertised"
            )
        if self._connections_on != (connections is not None):
            raise ValueError(
                "ToolWiring(connections_on=…) and build_runner(connections=…) disagree: "
                "tools that act as the person are advertised exactly when the runner "
                "can hand them the person's connections"
            )
        if self._delegation_on != (delegation_svc is not None):
            raise ValueError(
                "ToolWiring(delegation_on=…) and build_runner(delegation_svc=…) disagree: "
                "a tool that hands a task to another agent is advertised exactly when "
                "the runner can post it"
            )
        tool_configs = self.registry.load_configs(env_file=dotenv_path)
        # A tool's description may follow its settings (``SettingsDescribed``):
        # the manifests written before they were read are written again, so
        # no process starts with the description of a tool it does not have.
        self.refresh_manifests()
        return ToolRunner(
            self.registry,
            directory=directory,
            admins=self.admins,
            gateway_admins=self.gateway_admins,
            gateway_caps=self.gateway_caps,
            allowlists=self.allowlists,
            session_allowlists=self.session_allowlists,
            tool_configs=tool_configs,
            interaction_svc=interaction_svc,
            file_svc=file_svc,
            confinement_mechanism=confinement_mechanism,
            reader_svc=reader_svc,
            task_svc=task_svc,
            delegation_svc=delegation_svc,
            conversation_resolver=conversation_resolver,
            received_files_for=received_files_for,
            stash_for=stash_for,
            connections=connections,
            tool_gate=tool_gate,
            builtin_confirmation=builtin_confirmation,
            builtins_to_confirm=self.builtins_to_confirm,
            clock=clock,
            turns=turns,
            telemetry=telemetry,
            telemetry_content=telemetry_content,
            call_policies=call_policies,
        )

    def build_server(
        self,
        runner: ToolRunner,
        *,
        session_proofs: SessionProofBook | None = None,
        model_proxy: ModelProxy | None = None,
        turns: TurnScopes | None = None,
        conversation_resolver: ConversationResolver | None = None,
        connections: ConnectionAccessFactory | None = None,
    ) -> ToolServer:
        """The HTTP door over ``runner`` at the settings' host and port, with
        the agents' tokens. ``turns``, ``conversation_resolver`` and
        ``connections`` are the model proxy's doors (the runner holds the same
        objects for a tool call's)."""
        if self._tools.model_proxy_enabled != (model_proxy is not None):
            raise ValueError(
                "ToolSettings(model_proxy_enabled=…) and build_server(model_proxy=…) disagree: a conversation "
                "is entitled to a model on a person's account exactly when the server can proxy the call"
            )
        if model_proxy is not None:
            # Each is a door every proxied call goes through; one left out
            # would refuse every call at run time, not say so here.
            missing = [
                name for name, given in (
                    ("turns=", turns), ("conversation_resolver=", conversation_resolver), ("connections=", connections),
                ) if given is None
            ]
            if missing:
                raise ValueError(
                    f"build_server(model_proxy=…) needs {', '.join(missing)} — the turn a call is made in, "
                    "the conversation it is made for, and the person's account it is made on"
                )
        return ToolServer(
            runner,
            tokens=self.tokens,
            host=self._tools.server_host,
            port=self._tools.server_port,
            session_proofs=session_proofs,
            model_proxy=model_proxy,
            turns=turns,
            conversation_resolver=conversation_resolver,
            connections=connections,
        )
