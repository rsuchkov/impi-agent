"""An agent's handle on a gateway, and what it is built from: the neutral
``GatewayConfig`` an application resolves from its own settings, the
``GatewayHandle`` a transport hands back, and — for a chat platform whose
library is an extra — the collaborators its adapter is built with
(``PlatformCollaborators``) and the shape of its builder.

Apart from the factory so that a platform's adapter
(``crucible.gateways.<kind>.handle``) and the factory that loads it read the
same names from a module that loads no platform: neither imports the other
for them.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from crucible.attachments import AttachmentStore
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.reactions import ReactionCommands
from crucible.loopguard import LoopGuard
from crucible.ports.chat.admin import ChatAdmin
from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.directory import AgentDirectory
from crucible.ports.chat.flow import MessageSink
from crucible.ports.chat.gateway import DM_REPLIES_TOP, Gateway
from crucible.ports.chat.keying import ConversationKey
from crucible.ports.following import TurnFollower

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

    from crucible.gateways.slack import SlackHome

# Slack's defaults for the two settings of its own the config carries — here,
# where the config reads them, because the Slack adapter's modules would
# import Slack for every application; the adapter reads them from here too.
# The prefix of a message shortcut an agent answers as a command: the callback
# id starts with it and the rest is the command name (crux_summarize ->
# "summarize"). Slack forbids custom slash commands inside threads, so a
# shortcut is the thread-aware entry. Configurable per deployment
# (SLACK_COMMAND_PREFIX) — a workspace may already have its own naming
# convention. And how a reply is posted: as blocks (``REPLY_FORMATS`` of the
# adapter's ``reply``).
DEFAULT_COMMAND_SHORTCUT_PREFIX = "crux_"
REPLY_BLOCKS = "blocks"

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


@dataclass(frozen=True)
class PlatformCollaborators:
    """What the factory was given that a chat platform's handle is built
    with: the collaborators every gateway shares, and Slack's own two."""

    directory: AgentDirectory
    loop_guard: LoopGuard
    dispatcher: GatewayDispatcher | None
    attachments: AttachmentStore | None
    keying: ConversationKey
    # Slack's own, typed by names only a type checker reads: the module loads
    # no Slack, and a Mattermost handle never touches the two. A Slack app the
    # application built itself, by agent; what it shows in its Slack Home.
    slack_apps: "Mapping[str, AsyncApp]"
    slack_home: "SlackHome | None"


class PlatformHandleBuilder(Protocol):
    """A platform adapter's ``gateway_handle``: one agent's handle from its
    config and the factory's collaborators."""

    def __call__(self, agent: str, config: GatewayConfig, collaborators: PlatformCollaborators) -> GatewayHandle: ...
