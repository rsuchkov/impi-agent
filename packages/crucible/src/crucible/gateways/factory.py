# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""GatewayFactory: build an agent's chat client + gateway for a configured
transport, so an application never branches on transport inline: it resolves a
neutral ``GatewayConfig`` from its own settings and hands it in.

The engine's own transports (ws, http, mcp) are built here. A chat platform's
library is an extra of the package (``crucible-kit[slack]``,
``crucible-kit[mattermost]``), so its handle is built by its adapter
(``crucible.gateways.<kind>.handle``), loaded the first time an agent is given
that gateway: an application that runs no Slack agent never imports Slack.
"""

import importlib
import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from crucible.attachments import AttachmentStore
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.handle import (
    GatewayConfig,
    GatewayHandle,
    PlatformCollaborators,
    PlatformHandleBuilder,
)
from crucible.gateways.http import PROMPT_HINT as HTTP_PROMPT_HINT
from crucible.gateways.http import HttpChatClient, HttpGateway, HttpHub
from crucible.gateways.mcp import PROMPT_HINT as MCP_PROMPT_HINT
from crucible.gateways.mcp import McpChatClient, McpGateway, McpHub
from crucible.gateways.ws import WsChatClient, WsGateway, WsHub
from crucible.loopguard import LoopGuard
from crucible.ports.chat.directory import AgentDirectory
from crucible.ports.chat.flow import MessageSink, TrackedSink
from crucible.ports.chat.gateway import GATEWAY_KINDS, Gateway
from crucible.ports.chat.keying import ConversationKey, PlatformKey
from crucible.tools.base import (
    CAP_DELEGATION,
    CAP_FORMS,
    CAP_READ_LATER,
    CAP_WIDGETS,
)

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

    from crucible.gateways.slack import SlackHome

logger = logging.getLogger(__name__)

# The gateways whose platform library is an extra, by kind: the module that
# builds that kind's handle (its ``gateway_handle``, a ``PlatformHandleBuilder``).
# The extra is named after the kind.
_PLATFORM_HANDLE_MODULES = {
    "mattermost": "crucible.gateways.mattermost.handle",
    "slack": "crucible.gateways.slack.handle",
}


def _platform_handle_builder(kind: str) -> PlatformHandleBuilder:
    """The handle builder of a platform gateway ``kind`` (one of
    ``_PLATFORM_HANDLE_MODULES``), importing its adapter — and so its library —
    now. Raises ImportError naming the extra to install when the library is
    missing; a module of the package itself that fails to import is a fault
    and is raised as it is."""
    try:
        module = importlib.import_module(_PLATFORM_HANDLE_MODULES[kind])
    except ModuleNotFoundError as exc:
        if (exc.name or "").partition(".")[0] == "crucible":
            raise
        raise ImportError(
            f"the {kind} gateway needs crucible-kit[{kind}]: pip install 'crucible-kit[{kind}]' ({exc})",
            name=exc.name,
        ) from exc
    return module.gateway_handle


class GatewayFactory:
    def __init__(
        self,
        *,
        directory: AgentDirectory,
        loop_guard: LoopGuard,
        dispatcher: GatewayDispatcher | None,
        ws_hub: WsHub | None = None,
        http_hub: HttpHub | None = None,
        mcp_hub: McpHub | None = None,
        attachments: AttachmentStore | None = None,
        keying: ConversationKey | None = None,
        slack_apps: "Mapping[str, AsyncApp] | None" = None,
        slack_home: "SlackHome | None" = None,
    ) -> None:
        self._ws_hub = ws_hub
        self._http_hub = http_hub
        self._mcp_hub = mcp_hub
        self._platform_collaborators = PlatformCollaborators(
            directory=directory, loop_guard=loop_guard, dispatcher=dispatcher,
            # Where a gateway saves what a sender attached (None = files are
            # ignored), under the conversation as the application keys it — the
            # same key the flow and the coalescer use, so a tool finds the file
            # in the conversation's directory.
            attachments=attachments, keying=keying or PlatformKey(),
            # A Slack app the application built itself, by agent — with
            # listeners of its own already on it, which Bolt then tries before
            # the gateway's. An agent without one gets an app built from its
            # bot token.
            slack_apps=slack_apps or {},
            # What the application shows in its Slack Home and does with
            # context changes (None: the events are taken and nothing is shown).
            slack_home=slack_home,
        )
        self._builders: dict[str, Callable[[str, GatewayConfig], GatewayHandle | None]] = {
            "mattermost": self._platform_handle,
            "slack": self._platform_handle,
            "ws": self._ws,
            "http": self._http,
            "mcp": self._mcp,
        }

    def create(self, agent: str, config: GatewayConfig) -> GatewayHandle | None:
        """Build the gateway for ``agent`` from ``config``, or None (with a logged
        reason) if the transport kind is unknown. The application resolves tokens
        before calling, so a runnable ``config`` always yields a handle."""
        builder = self._builders.get(config.kind)
        if builder is None:
            logger.warning(
                "agent %s: unknown gateway %r (one of %s) — skipping",
                agent, config.kind, ", ".join(GATEWAY_KINDS),
            )
            return None
        return builder(agent, config)

    def _platform_handle(self, agent: str, config: GatewayConfig) -> GatewayHandle:
        return _platform_handle_builder(config.kind)(agent, config, self._platform_collaborators)

    def _ws(self, agent: str, config: GatewayConfig) -> GatewayHandle | None:
        hub = self._ws_hub
        if hub is None:
            logger.warning(
                "agent %s: gateway 'ws' but the app built no WsHub — skipping", agent
            )
            return None
        chat = WsChatClient(hub, agent)

        def create_gateway(sink: MessageSink) -> Gateway:
            # The hub owns the shared server; the per-agent gateway only carries
            # the lifecycle contract. Registration here (not at handle build)
            # because the sink exists only now.
            hub.register_agent(agent, sink, chat)
            return WsGateway(agent)

        return GatewayHandle(
            chat=chat, admin=None, create_gateway=create_gateway,
            prompt_hint="", needs_http_receiver=False,
            # A service speaking protocol 1 answers no card, and which protocol
            # a service speaks is known only once it connects: a task,
            # confirmed every time, could wait for a yes that cannot come.
            denied_caps=frozenset({CAP_DELEGATION}),
            # A service speaking protocol 2 follows its turns through the client.
            follower=chat,
        )

    def _http(self, agent: str, config: GatewayConfig) -> GatewayHandle | None:
        hub = self._http_hub
        if hub is None:
            logger.warning(
                "agent %s: gateway 'http' but the app built no HttpHub — skipping", agent
            )
            return None
        chat = HttpChatClient(hub.turns, agent)

        def create_gateway(sink: MessageSink) -> Gateway:
            # The hub answers a caller with the turn's outcome, so its sink has to
            # be one that reports outcomes (the coalescer is).
            if not isinstance(sink, TrackedSink):
                raise TypeError("the http gateway needs a sink that reports turn outcomes")
            hub.register_agent(agent, sink, chat)
            return HttpGateway(agent)

        return GatewayHandle(
            chat=chat, admin=None, create_gateway=create_gateway,
            prompt_hint=HTTP_PROMPT_HINT, needs_http_receiver=False,
            # A caller reads a journal and answers what blocks the turn — a
            # confirmation. A button the agent fires and forgets, or a form,
            # would start a turn nobody tracks; those stay on chat platforms.
            # A task for another agent is the engine's to carry, so that goes.
            denied_caps=frozenset({CAP_WIDGETS, CAP_FORMS}),
        )

    def _mcp(self, agent: str, config: GatewayConfig) -> GatewayHandle | None:
        hub = self._mcp_hub
        if hub is None:
            logger.warning(
                "agent %s: gateway 'mcp' but the app built no McpHub — skipping", agent
            )
            return None
        chat = McpChatClient(hub.turns, agent, cards=hub.cards, asker_of=hub.asker_of)

        def create_gateway(sink: MessageSink) -> Gateway:
            if not isinstance(sink, TrackedSink):
                raise TypeError("the mcp gateway needs a sink that reports turn outcomes")
            hub.register_agent(agent, sink, chat)
            return McpGateway(agent)

        return GatewayHandle(
            chat=chat, admin=None, create_gateway=create_gateway,
            prompt_hint=MCP_PROMPT_HINT, needs_http_receiver=False,
            # The client on the other end is a program speaking for the person:
            # nothing it clicks or fills in is the person's. A card goes to the
            # person through the application (ApprovalCards); a widget, a
            # form and a task for another agent have nowhere to go.
            denied_caps=frozenset({CAP_WIDGETS, CAP_FORMS, CAP_DELEGATION, CAP_READ_LATER}),
        )
