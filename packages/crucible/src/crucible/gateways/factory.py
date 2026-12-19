"""GatewayFactory: build an agent's chat client + gateway for a configured
transport. All transport-specific construction — the Mattermost driver, the Slack
AsyncApp, which gateway class — lives here, so an application never branches on
transport inline: it resolves a neutral ``GatewayConfig`` from its own settings and
hands it in.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from mattermostautodriver import AsyncTypedDriver
from slack_bolt.async_app import AsyncApp

from crucible.attachments import AttachmentStore
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.http import PROMPT_HINT as HTTP_PROMPT_HINT
from crucible.gateways.http import HttpChatClient, HttpGateway, HttpHub
from crucible.gateways.mattermost import (
    MattermostChatClient,
    MattermostGateway,
    driver_options,
)
from crucible.gateways.mcp import PROMPT_HINT as MCP_PROMPT_HINT
from crucible.gateways.mcp import McpChatClient, McpGateway, McpHub
from crucible.gateways.reactions import ReactionCommands
from crucible.gateways.slack import (
    DEFAULT_COMMAND_SHORTCUT_PREFIX,
    SlackChatClient,
    SlackGateway,
    SlackHome,
)
from crucible.gateways.slack import PROMPT_HINT as SLACK_PROMPT_HINT
from crucible.gateways.slack.reply import REPLY_BLOCKS, REPLY_TEXT
from crucible.gateways.ws import WsChatClient, WsGateway, WsHub
from crucible.loopguard import LoopGuard
from crucible.ports.chat.admin import ChatAdmin
from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.directory import AgentDirectory
from crucible.ports.chat.flow import MessageSink, TrackedSink
from crucible.ports.chat.gateway import (
    DM_REPLIES_THREAD,
    DM_REPLIES_TOP,
    GATEWAY_KINDS,
    Gateway,
)
from crucible.ports.chat.keying import ConversationKey, PlatformKey
from crucible.ports.following import TurnFollower
from crucible.tools.base import (
    CAP_DELEGATION,
    CAP_EPHEMERAL,
    CAP_FORMS,
    CAP_READ_LATER,
    CAP_WIDGETS,
)

logger = logging.getLogger(__name__)

# Gateway kinds that deliver interactive callbacks over HTTP, so a deployment with
# any such agent needs the interactions receiver. (Slack drives its socket instead.)
_HTTP_CALLBACK_KINDS = frozenset({"mattermost"})


def needs_http_receiver(kind: str) -> bool:
    """Whether a gateway of this kind delivers callbacks over HTTP — lets the app
    decide up front (before building handles) if the HTTP receiver is required."""
    return kind in _HTTP_CALLBACK_KINDS


@dataclass(frozen=True)
class GatewayConfig:
    """The resolved, transport-neutral inputs the factory needs to build one
    agent's gateway. An application maps its own settings onto this (which agent
    runs on which transport, and with which tokens)."""

    kind: str  # "mattermost" | "slack" | "ws" | "http" | "mcp"
    reply_to_agents: bool = True
    max_post_chars: int = 16000
    # Mattermost
    mattermost_url: str = ""
    mm_token: str = ""
    # Slack
    slack_bot_token: str = ""
    slack_app_token: str = ""
    slack_command_prefix: str = DEFAULT_COMMAND_SHORTCUT_PREFIX  # command shortcuts
    slack_agent_sessions: bool = False  # the bot is an agent in Slack's panel: a turn marks its session processing
    slack_reply_format: str = REPLY_BLOCKS  # how a reply is posted: blocks (tables, charts) | text (the old way, for a while)
    dm_replies: str = DM_REPLIES_TOP  # where a top-level direct message is answered: top | thread
    # Reactions that run a command, on either chat platform; an empty map =
    # none. Needs a dispatcher, like a shortcut does.
    reaction_commands: ReactionCommands = field(default_factory=ReactionCommands)
    # ws carries no per-agent secrets: access is authorized by the client
    # services' tokens on the hub, not by the agent.


@dataclass
class GatewayHandle:
    """One agent's live chat presence: its client, its admin client (when the
    transport supports channel administration), a factory that produces the gateway
    once the message sink is built, the text to append to its system prompt (gateway
    formatting rules), and whether its transport needs the HTTP interactions
    receiver (Mattermost delivers callbacks over HTTP; Slack over its socket)."""

    chat: ChatClient
    admin: ChatAdmin | None
    create_gateway: Callable[[MessageSink], Gateway]
    prompt_hint: str = ""
    needs_http_receiver: bool = False
    # Extra capabilities this gateway kind provides beyond what admin/interactivity
    # imply (e.g. CAP_EPHEMERAL on Mattermost/Slack, absent on ws). Unioned into the
    # agent's cap set in ToolWiring.enroll.
    caps: frozenset[str] = frozenset()
    # Capabilities this gateway kind cannot honour even when the deployment has
    # them: a widget the agent fires and forgets, a form, on a transport where
    # nothing can click back into a conversation. Subtracted in ToolWiring.enroll.
    denied_caps: frozenset[str] = frozenset()
    # Who follows the agent's turns through this gateway as they run, for the
    # flow (``AgentFlow(followers=)``); None for a gateway nobody follows.
    follower: TurnFollower | None = None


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
        slack_apps: Mapping[str, AsyncApp] | None = None,
        slack_home: SlackHome | None = None,
    ) -> None:
        self._directory = directory
        self._loop_guard = loop_guard
        self._dispatcher = dispatcher
        self._ws_hub = ws_hub
        self._http_hub = http_hub
        self._mcp_hub = mcp_hub
        # Where a gateway saves what a sender attached (None = files are ignored),
        # under the conversation as the application keys it — the same key the
        # flow and the coalescer use, so a tool finds the file in the
        # conversation's directory.
        self._attachments = attachments
        self._keying: ConversationKey = keying or PlatformKey()
        # A Slack app the application built itself, by agent — with listeners
        # of its own already on it, which Bolt then tries before the gateway's.
        # An agent without one gets an app built here from its bot token.
        self._slack_apps: Mapping[str, AsyncApp] = slack_apps or {}
        # What the application shows in its Slack Home and does with context
        # changes (None: the events are taken and nothing is shown).
        self._slack_home = slack_home
        self._builders: dict[str, Callable[[str, GatewayConfig], GatewayHandle | None]] = {
            "mattermost": self._mattermost,
            "slack": self._slack,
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

    def _mattermost(self, agent: str, config: GatewayConfig) -> GatewayHandle:
        driver = AsyncTypedDriver(driver_options(config.mattermost_url, config.mm_token))
        chat = MattermostChatClient(driver, max_post_chars=config.max_post_chars)
        dm_thread = config.dm_replies == DM_REPLIES_THREAD

        def create_gateway(sink: MessageSink) -> Gateway:
            return MattermostGateway(
                driver, sink, chat,
                agent=agent,
                dispatcher=self._dispatcher,
                directory=self._directory, loop_guard=self._loop_guard,
                reply_to_agents=config.reply_to_agents,
                attachments=self._attachments, keying=self._keying,
                reaction_commands=config.reaction_commands,
                dm_thread=dm_thread,
            )

        return GatewayHandle(
            chat=chat, admin=chat, create_gateway=create_gateway,
            prompt_hint="", needs_http_receiver=needs_http_receiver(config.kind),
            caps=frozenset({CAP_EPHEMERAL}),
        )

    def _slack(self, agent: str, config: GatewayConfig) -> GatewayHandle:
        app = self._slack_apps.get(agent) or AsyncApp(token=config.slack_bot_token)
        if config.slack_reply_format == REPLY_TEXT:
            logger.warning(
                "agent %s: SLACK_REPLY_FORMAT=text posts replies the way before blocks; the setting is "
                "deprecated and goes in a later release", agent,
            )
        chat = SlackChatClient(
            app.client, max_post_chars=config.max_post_chars, agent_sessions=config.slack_agent_sessions,
            reply_format=config.slack_reply_format,
        )

        def create_gateway(sink: MessageSink) -> Gateway:
            return SlackGateway(
                app, config.slack_app_token, sink, chat,
                agent=agent, poster=chat, dispatcher=self._dispatcher,
                directory=self._directory, loop_guard=self._loop_guard,
                reply_to_agents=config.reply_to_agents,
                command_prefix=config.slack_command_prefix,
                attachments=self._attachments, keying=self._keying,
                reaction_commands=config.reaction_commands, home=self._slack_home,
                dm_thread=config.dm_replies == DM_REPLIES_THREAD,
            )

        return GatewayHandle(
            chat=chat, admin=chat, create_gateway=create_gateway,
            prompt_hint=SLACK_PROMPT_HINT, needs_http_receiver=needs_http_receiver(config.kind),
            caps=frozenset({CAP_EPHEMERAL}),
        )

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
