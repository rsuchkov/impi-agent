# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""InteractionWiring: an application's interactivity plumbing, built from an
``IntegrationsSettings`` config and an ``AgentPresence``.

Builds the blocking UI bridge, the transport-neutral dispatcher, the interaction
service, and (when ``needs_receiver``) the HTTP callback receiver — all up front,
all reading the presence lazily. The receiver's ``CallbackCodec`` is injected; the
interactions layer never imports a gateway. Holds no per-agent state — the app owns
the presence registry, so there is no ``register`` and no ``finalize``.

A convenience for composition roots; an app may wire these pieces by hand instead.
"""

from collections.abc import Callable, Mapping

from crucible.approvals import PendingApprovals
from crucible.config import IntegrationsSettings
from crucible.interactions.callbacks import CallbackCodec
from crucible.interactions.dispatcher import InteractionDispatcher
from crucible.interactions.pending_ui import PendingUiRequests
from crucible.interactions.presence import AgentPresence
from crucible.interactions.screens import ScreenRegistry
from crucible.interactions.server import (
    AgentUserId,
    CommandTokens,
    InteractionsServer,
    LiveAgents,
)
from crucible.interactions.service import InteractionService
from crucible.interactions.toolgate import ToolGate
from crucible.interactions.ui_bridge import WidgetUiBridge
from crucible.ports.admission import TurnAdmission
from crucible.ports.card_inputs import CardInputs
from crucible.ports.chat.keying import PersonKey
from crucible.ports.chat.types import IncomingMessage
from crucible.ports.replica import ClickForwarder, Replica
from crucible.ports.telemetry import Telemetry
from crucible.ports.turn import BoundTurns
from crucible.store.base import Store


class InteractionWiring:
    """``needs_receiver`` (whether any agent runs on an HTTP-callback gateway) is
    resolved by the app up front, so everything can be built in the constructor.
    """

    def __init__(
        self,
        integrations: IntegrationsSettings,
        sessions: Store,
        presence: AgentPresence,
        *,
        codec: CallbackCodec,
        needs_receiver: bool,
        command_tokens: CommandTokens | None = None,
        agents: LiveAgents | None = None,
        default_agent: str = "",
        agent_user_id: AgentUserId | None = None,
        screens: ScreenRegistry | None = None,
        approvals: PendingApprovals | None = None,
        tool_max_grant_s: int = 900,
        tool_max_grant_s_by_gateway: Mapping[str, int] | None = None,
        tool_approvers: tuple[str, ...] = (),
        tool_call_grant_ttl_s: int = 86400,
        card_inputs: CardInputs | None = None,
        replica: Replica | None = None,
        clicks: ClickForwarder | None = None,
        stop_command: str = "",
        people: PersonKey | None = None,
        telemetry: Telemetry | None = None,
        turns: BoundTurns | None = None,
        admission: TurnAdmission | None = None,
    ) -> None:
        # The concrete store, not the SessionStore port: the dispatcher/interaction
        # service need its InteractionStore + FormStore facets too.
        self.enabled = integrations.enabled
        self.pending_ui: PendingUiRequests | None = None
        self.ui_bridge: WidgetUiBridge | None = None
        self.dispatcher: InteractionDispatcher | None = None
        self.interaction_svc: InteractionService | None = None
        self.receiver: InteractionsServer | None = None
        self.tool_gate: ToolGate | None = None
        if not integrations.enabled:
            # Interactions off: a runtime mid-turn UI request falls back to the
            # session's auto-reject backstop; no widgets/forms, no receiver.
            return

        self.pending_ui = PendingUiRequests()
        # Blocking UI bridge: a runtime mid-turn confirm/select becomes a widget the
        # turn waits on. Feeds the runtime.
        # Several replicas: every question asked here carries this replica's
        # id in its token, so a click that lands elsewhere is handed back; and
        # a click here on another replica's question goes to it.
        replica_id = replica.id if replica is not None else ""
        self.ui_bridge = WidgetUiBridge(
            presence, sessions, self.pending_ui,
            callback_url=integrations.interact_url, timeout=integrations.ui_timeout,
            replica_id=replica_id, places=turns, turns=turns,
        )
        # Transport-neutral dispatch: resolves a blocking mid-turn request or feeds a
        # click back as a synthetic message. Shared by the HTTP receiver and every
        # socket-driven gateway. Feeds the gateway factory.
        self.dispatcher = InteractionDispatcher(
            sessions, presence, self.pending_ui, sessions,
            # Commands the engine answers itself, and the clicks that redraw them.
            screens=screens,
            # Requests for authorization — a credential, a gated tool call —
            # and the clicks that answer them.
            approvals=approvals,
            callback_url=integrations.interact_url,
            replica=replica, replicas=sessions if replica is not None else None, clicks=clicks,
            # Who a platform id is across gateways — the application's answer
            # (None: each platform id is a person of its own).
            people=people,
            stop_command=stop_command,
            # Whether the person who clicked may act now: the rule the flows
            # ask about a message, asked about every click (None: all are).
            admission=admission,
        )
        # One service for widgets (ask) and forms (open_form). The one concrete store
        # backs all three store facets.
        self.interaction_svc = InteractionService(
            presence, sessions, sessions, sessions,
            callback_url=integrations.interact_url,
            # So a turn can open a screen too, not only a slash command.
            screens=screens,
            # Where the turn answers, so a widget is posted there — in the
            # thread under the person's message, in a direct message answered so.
            places=turns,
        )
        # The gate the tool server consults before a tool that declares a
        # confirmation. Built here because it needs exactly what this wiring
        # already holds: the presence, the store and the pending registry.
        if approvals is not None:
            self.tool_gate = ToolGate(
                presence, sessions, sessions, approvals,
                callback_url=integrations.interact_url,
                timeout_s=integrations.ui_timeout,
                max_grant_s=tool_max_grant_s,
                max_grant_s_by_gateway=tool_max_grant_s_by_gateway,
                approvers=frozenset(tool_approvers),
                replica_id=replica_id,
                people=people,
                telemetry=telemetry,
                places=turns, events=turns, turns=turns,
                call_grant_ttl_s=tool_call_grant_ttl_s,
                card_inputs=card_inputs,
            )
        # The HTTP receiver is only for gateways that deliver callbacks over HTTP
        # (Mattermost); socket gateways (Slack) drive the same dispatcher over their
        # socket, so a Slack-only deployment builds no receiver (and binds no port).
        if needs_receiver:
            self.receiver = InteractionsServer(
                self.dispatcher, codec, presence,
                host=integrations.host, port=integrations.port,
                secret=integrations.secret,
                dialog_submit_url=integrations.dialog_url,
                command_tokens=command_tokens,
                # Enough to answer /command/default without the app restating
                # the rule: who is running, and which of them is the default.
                agents=agents,
                default_agent=default_agent,
                # Which direct message is the agent's own, for a command.
                agent_user_id=agent_user_id,
            )

    def on_arrival_for(self, name: str) -> Callable[[IncomingMessage], object] | None:
        # A real message cancels any blocking UI request outstanding in that
        # conversation (the user typed instead of clicking).
        pending = self.pending_ui
        if pending is None:
            return None
        return lambda m: pending.cancel_for_conversation(name, m.conversation_id)
