"""Application settings loaded from environment / .env (pydantic-settings).

No module-level singleton on purpose: ``main.py`` builds one Settings and
injects it by constructor — tests construct their own without env games.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import ClassVar

from dotenv import dotenv_values
from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from crucible.confinement import (
    GVISOR_NETWORKS,
    GVisor,
    Landlock,
    Mechanism,
    check_mechanism,
)
from crucible.ports.agent.confinement import check_confinement_level
from crucible.ports.agent.inherited_env import check_inherited_env
from crucible.ports.agent.model_ref import check_model_ref, check_provider_has_model
from crucible.ports.agent.runtime import Deltas
from crucible.ports.chat.gateway import (
    DM_REPLIES,
    check_app_gateway_kinds,
    nameable_gateway_kinds,
)
from crucible.ports.traces import TRACE_AFTER
from crucible.receiver_paths import RECEIVER_SECRET_RE, callback_path

# The backend names, spelled out rather than imported. `crucible.store` owns the
# vocabulary and is the thing that rejects an unknown one; configuration sits
# BELOW the store — a tool reads settings, and a tool may not reach the store —
# so the literal is repeated here instead of the layering being bent to save it.
_SQLITE = "sqlite"


def _detect_lan_ip() -> str:
    """The host's primary outbound-interface IPv4. A UDP connect sends nothing —
    it just makes the kernel pick the route, revealing the local address. Falls
    back to host.containers.internal if there's no route."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "host.containers.internal"
    finally:
        s.close()


def _app_gateway_kinds(raw: str) -> tuple[str, ...]:
    """APP_GATEWAYS (CSV) as gateway kinds; ValueError naming the setting."""
    try:
        return check_app_gateway_kinds(kind.strip().lower() for kind in raw.split(",") if kind.strip())
    except ValueError as exc:
        raise ValueError(f"APP_GATEWAYS: {exc}") from exc


def _seconds_by_gateway(raw: str, app_gateways: tuple[str, ...] = ()) -> dict[str, int]:
    """``TOOL_MAX_GRANT_S_BY_GATEWAY``: ``kind=seconds`` pairs, comma-separated."""
    out: dict[str, int] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        kind, sep, seconds = part.partition("=")
        if not sep or not kind.strip() or not seconds.strip().isdigit():
            raise ValueError(f"TOOL_MAX_GRANT_S_BY_GATEWAY: {part!r} is not <gateway>=<seconds>")
        name = kind.strip().lower()
        if name not in nameable_gateway_kinds(app_gateways):
            # A ceiling on a misspelt gateway would quietly guard nothing.
            raise ValueError(
                f"TOOL_MAX_GRANT_S_BY_GATEWAY: {name!r} is not a gateway (one of {', '.join(nameable_gateway_kinds(app_gateways))})"
            )
        out[name] = int(seconds.strip())
    return out


# How a model upstream takes the token: ``bearer`` is ``Authorization: Bearer``;
# any other word is the header the token goes in as it is (``x-api-key``).
AUTH_BEARER = "bearer"


# The deltas a ws service may be allowed (WS_SERVICE_DELTAS__<NAME>).
DELTAS_TEXT = "text"
DELTAS_THOUGHTS = "thoughts"
DELTAS_WORDS = (DELTAS_TEXT, DELTAS_THOUGHTS)


@dataclass(frozen=True)
class ModelUpstream:
    """Where a connections provider's accounts are spent by the model proxy
    (``crucible.model_proxy``): the base URL the runtime's request path is
    appended to, and how the token is presented."""

    url: str
    auth: str = AUTH_BEARER


class ToolSettings(BaseModel):
    """Tool-SERVER config as its own model (not per-tool settings — those belong
    to each tool). Bound from flat env names on Settings (see ``Settings.tools``)
    — flat, not TOOLS__* nested, to avoid colliding with AGENTS_MM_TOKEN__*."""

    enabled: bool
    server_host: str
    server_port: int
    # Ceiling on "allow this tool for a while". Shorter than a secret's by
    # default: leave bash open and you have left everything open.
    max_grant_s: int
    # A ceiling of a gateway's own, by gateway kind; 0 = no window there at
    # all, and none opened elsewhere lets a call from there through.
    max_grant_s_by_gateway: Mapping[str, int] = Field(default_factory=dict)
    # Who may answer a tool's confirmation card, by platform user id. Empty =
    # the person whose message started the turn.
    approvers: tuple[str, ...] = ()
    # How long a call an application granted ahead (``ToolGate.grant_call``)
    # waits to be made before the grant lapses unused.
    call_grant_ttl_s: int = 86400
    # What an agent should CALL, when that is not the same as what this binds.
    # They differ as soon as the agent is not in this container: the bind may be
    # 0.0.0.0 and the caller needs a name that resolves on its own network.
    # Empty = they are the same thing, which is the single-container case.
    public_url: str = ""
    # Whether the server also proxies model calls made with a person's own
    # account (``crucible.model_proxy``); off, such a model is refused.
    model_proxy_enabled: bool = False

    @property
    def server_url(self) -> str:
        return self.public_url or f"http://{self.server_host}:{self.server_port}"


def _checked_ports(key: str, raw: str) -> tuple[int, ...]:
    """A CSV of TCP ports as ints, each once, or ``ValueError`` naming the key."""
    ports: list[int] = []
    for item in (p.strip() for p in raw.split(",") if p.strip()):
        if not item.isdigit() or not 0 < int(item) < 65536:
            raise ValueError(f"{key}: {item!r} is not a TCP port (1–65535)")
        if int(item) not in ports:
            ports.append(int(item))
    return tuple(ports)


def _gvisor_name_servers(raw: str) -> tuple[str, ...]:
    """A CSV of IPv4 addresses, each once, or ``ValueError`` naming the key:
    a sandbox's own network carries IPv4, and its resolver takes addresses."""
    servers: list[str] = []
    for item in (p.strip() for p in raw.split(",") if p.strip()):
        try:
            address = ipaddress.IPv4Address(item)
        except ValueError:
            raise ValueError(f"RUNTIME_GVISOR_DNS: {item!r} is not an IPv4 address") from None
        if address.is_loopback:
            raise ValueError(f"RUNTIME_GVISOR_DNS: {item!r} is this machine's loopback, which a sandbox does not reach")
        if str(address) not in servers:
            servers.append(str(address))
    return tuple(servers)


def _checked_env_names(key: str, raw: str, reserved: tuple[str, ...]) -> list[str]:
    """The names a CSV setting lists, each one a name or family a runtime
    process may inherit — or ValueError naming ``key``."""
    names = [n.strip() for n in raw.split(",") if n.strip()]
    for name in names:
        try:
            check_inherited_env(name, reserved=reserved)
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from exc
    return names


# An emoji name as Slack and Mattermost spell one ("white_check_mark", "+1",
# "-1"), and a command word as a slash command takes it.
_EMOJI_NAME = re.compile(r"^[a-z0-9_+-]+$")
_COMMAND_WORD = re.compile(r"^[a-z0-9_-]+$")


def _checked_bool(key: str, raw: str) -> bool:
    """A per-agent boolean as pydantic reads one — true/false, 1/0, yes/no,
    on/off — or ValueError naming the key."""
    word = raw.strip().lower()
    if word in ("true", "1", "yes", "on", "t", "y"):
        return True
    if word in ("false", "0", "no", "off", "f", "n", ""):
        return False
    raise ValueError(f"{key}: {raw!r} is not a boolean (true/false)")


def _checked_dm_replies(key: str, raw: str) -> str:
    """``top`` or ``thread`` — or ValueError naming the key."""
    word = raw.strip().lower()
    if word not in DM_REPLIES:
        raise ValueError(f"{key}: {raw!r} is not a place to answer; one of {', '.join(DM_REPLIES)}")
    return word


def _checked_reaction_commands(key: str, raw: str) -> dict[str, str]:
    """The emoji -> command map a CSV setting spells, ``emoji=command`` or a
    bare ``emoji`` (then the command is the emoji's name) — or ValueError
    naming ``key``."""
    commands: dict[str, str] = {}
    for part in (p.strip() for p in raw.split(",") if p.strip()):
        emoji, _, command = part.partition("=")
        emoji, command = emoji.strip().strip(":").lower(), command.strip().lstrip("/")
        if not _EMOJI_NAME.match(emoji):
            raise ValueError(f"{key}: {emoji!r} is not an emoji name (letters, digits, _ + -)")
        command = command or emoji
        if not _COMMAND_WORD.match(command):
            raise ValueError(f"{key}: {command!r} is not a command word (letters, digits, _ -)")
        commands[emoji] = command
    return commands


def _checked_model_refs(key: str, raw: str) -> tuple[str, ...]:
    """The provider/model references a CSV setting lists — or ValueError
    naming ``key``."""
    refs: list[str] = []
    for part in (p for p in raw.split(",") if p.strip()):
        try:
            refs.append(check_model_ref(part))
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from exc
    return tuple(refs)


class IntegrationsSettings(BaseModel):
    """The outbound-callback receiver for widgets. Binds 0.0.0.0 (MM reaches it
    from its container); ``public_url`` is what MM actually calls back to."""

    enabled: bool
    host: str
    port: int
    public_url: str  # e.g. http://host.containers.internal:8423
    # Empty = the bare endpoints, trusted on arrival. See Settings.integrations_secret.
    secret: str = ""
    ui_timeout: float  # blocking UI request: seconds to await the human before default-reject

    @property
    def interact_url(self) -> str:
        """Callback for widget/form buttons (a click)."""
        return self._endpoint("interact")

    @property
    def dialog_url(self) -> str:
        """Callback for a modal form's submission."""
        return self._endpoint("dialog")

    def command_url(self, agent: str) -> str:
        """Request URL to register a slash command with, for one agent — the path
        carries the agent, since a command payload doesn't say whom it addresses."""
        return self._endpoint(f"command/{agent}")

    def _endpoint(self, path: str) -> str:
        # Safe join: a trailing slash on public_url must not double up.
        return f"{self.public_url.rstrip('/')}{callback_path(path, secret=self.secret)}"


class SchedulerSettings(BaseModel):
    """The ticker over the task store. Flat env names on Settings, like the
    other groups here (SCHEDULER_TICK_S, not SCHEDULER__TICK_S)."""

    enabled: bool
    tick_s: float
    timezone: str  # IANA default for tasks that name none
    max_concurrent: int
    run_deadline_s: float
    startup_grace_s: float
    max_failures: int  # consecutive failures before a task is paused
    max_tasks_per_agent: int
    max_tasks_per_conversation: int
    drain_s: float  # at shutdown, how long a run in flight may finish before it is cancelled
    task_retention_days: int  # a finished task and its runs are kept this long


# How long the runtime's tool extension waits for the tool server to answer a
# call before it gives up and tells the model the call failed (the pi bridge's
# CALL_DEADLINE_MS, extension/request.ts, kept equal to it). A wait for a
# human has to be over well before that: past it, the model is told "failed",
# retries, and a late answer would run the first call as well as the second.
TOOL_CALL_DEADLINE_S = 300.0
# How much earlier than the deadline a human-answer window must close, so the
# refusal reaches the model before the extension stops listening.
_DEADLINE_MARGIN_S = 30.0


# The runtimes an agent may run on, as ``runtime.kind`` and ``DEFAULT_RUNTIME``
# spell them: pi, Claude Code and Codex through their ACP adapters, and
# Antigravity, which speaks ACP itself. The
# application maps each word to its driver, in the one module of its own that
# names them.
RUNTIME_PI = "pi"
RUNTIME_CLAUDE = "claude"
RUNTIME_CODEX = "codex"
RUNTIME_ANTIGRAVITY = "antigravity"
RUNTIME_KINDS = (RUNTIME_PI, RUNTIME_CLAUDE, RUNTIME_CODEX, RUNTIME_ANTIGRAVITY)


class Settings(BaseSettings):
    """Base engine + gateway configuration. An application subclasses this to add
    its own fields (see ImpiSettings). Extend as the system grows."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # What this application calls its inventory when the deployment does not
    # name one. ONE name, not one per backend: the `.db` suffix and the data_dir
    # it sits in are SQLite's business, not the application's, so a subclass
    # names itself once and gets `{data_dir}/<name>.db` on a file backend and a
    # database of the same name on a server one.
    STORE_NAME: ClassVar[str] = "agent"
    # The application's own families of secret settings, beside the engine's
    # (``inherited_env.RESERVED_PREFIXES``): a runtime process may never be
    # handed them by a pattern, from a profile or from these settings.
    APP_SECRET_PREFIXES: ClassVar[tuple[str, ...]] = ()

    # LLM via a custom OpenAI-compatible endpoint (optional provider extension).
    # Empty when the ChatGPT subscription is used — pi authenticates itself
    # via its own OAuth store (~/.pi/agent/auth.json).
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_verify_ssl: bool = True

    # Mattermost gateway.
    mattermost_url: str = "http://localhost:8065"
    mattermost_token: str = ""
    mm_max_post_chars: int = 16000  # chunk threshold; MM MaxPostSize default 16383

    # Slack gateway (Socket Mode; interactivity arrives over the WebSocket, so no
    # HTTP receiver is needed). Empty tokens = the Slack gateway is not started.
    slack_bot_token: str = ""  # xoxb-… bot token
    slack_app_token: str = ""  # xapp-… app-level token for Socket Mode
    # Message shortcuts whose callback id starts with this are commands, and the
    # rest of the id is the command name (crux_summarize -> "summarize"). Change
    # it to match a workspace's own naming; empty = every shortcut is a command.
    slack_command_prefix: str = "crux_"
    # Whether the Slack bot is an agent in Slack's Agents panel (the app has
    # `agent_view`): a turn then marks its session `processing` — the working
    # indicator and Slack's Stop button — and `active` after. A session is a
    # thread to Slack: the one the turn answers in, or, with DM_REPLIES=top, the
    # one Slack opens under the person's message for the status alone. Per
    # agent: AGENTS_SLACK_AGENT_SESSIONS__<AGENT>.
    slack_agent_sessions: bool = False
    # Where a top-level direct message is answered, on Mattermost and Slack
    # alike: `top` — at the top of the DM, as before; `thread` — in a thread
    # under the person's message (where a Slack agent session lives). The
    # conversation is the DM either way. Per agent: AGENTS_DM_REPLIES__<AGENT>.
    dm_replies: str = "top"

    # Reactions that are commands, on Mattermost and Slack alike: CSV of
    # `emoji=command` (or a bare `emoji`, meaning /emoji). A person putting that
    # emoji on a message runs the command in that message's conversation, as a
    # slash command or a shortcut would. This is the DEFAULT agent's map;
    # AGENTS_REACTION_COMMANDS__<AGENT> is each other agent's — per agent on
    # purpose, because every agent in a channel sees every reaction there, and
    # one emoji must not start all of them. Empty = reactions are not commands.
    reaction_commands: str = ""
    # How much of the reacted message is quoted under the command word.
    reaction_quote_limit: int = 1500
    # The command word that stops the agent's turn in flight in the conversation
    # it is typed in — as a slash command on Mattermost and Slack, or a reaction
    # mapped to it. Without the slash; empty = no such command (the ws `cancel`
    # frame and the http `/cancel` route stop a turn regardless).
    stop_command: str = "stop"

    # ws gateway (duplex WebSocket hub for custom client services). The hub is
    # started only when some agent runs on the "ws" gateway; access is per
    # SERVICE, via dynamic WS_SERVICE_TOKEN__<NAME> keys (see ws_services()).
    ws_host: str = "0.0.0.0"
    ws_port: int = 8424

    # http gateway (request/turn API for programs that cannot hold a socket).
    # Started only when some agent runs on the "http" gateway; access is per
    # CALLER, via dynamic HTTP_CALLER_TOKEN__<NAME> keys (see http_callers()).
    # 8425/8426 are the secret broker's and 8427 the agent containers' relay;
    # this one is next door.
    http_host: str = "0.0.0.0"
    http_port: int = 8428
    # The longest a poll may wait for new events. Every waiting poll holds a
    # connection — and, behind a proxy, one of its workers.
    http_max_wait_s: float = 8.0
    # On shutdown, how long to let the turns running on the hub finish after it
    # stopped taking new ones. A turn waiting on a confirmation can take minutes;
    # keep the orchestrator's grace period above this.
    http_drain_s: float = 20.0

    # Several engine processes on one store (pods behind a balancer): each one a
    # replica with an address the others reach it at, and one secret they share
    # for what they hand each other over the http hub's port — a turn for a
    # conversation another replica owns, a click on a card it posted. Both set =
    # conversations have owners and are forwarded; either empty = one process,
    # nothing is forwarded (two replicas then each serve what reaches them, and
    # a card answers only where it was posted).
    replica_url: str = ""  # e.g. http://10.0.3.7:8428 — this pod, the hub's port
    replica_token: str = ""

    @field_validator("replica_url")
    @classmethod
    def _replica_url_is_an_http_address(cls, value: str) -> str:
        url = value.strip().rstrip("/")
        if url and not url.startswith(("http://", "https://")):
            raise ValueError(f"REPLICA_URL: {value!r} is not an http(s) address of this engine")
        return url

    @property
    def replicated(self) -> bool:
        return bool(self.replica_url and self.replica_token.strip())

    # Which chat gateway an agent runs on ("mattermost" | "slack" | "ws" | "http"). The
    # default for all agents; override per agent with AGENTS_GATEWAY__<AGENT>.
    gateway: str = "mattermost"

    # Agents directory (profiles) + which agents to run. A plain directory, not
    # necessarily a git repo (it may be one, but nothing here assumes it).
    agents_path: str = ""
    agents_enabled: str = ""  # CSV of agent names; empty = all agents in the dir
    # The shared skill library any agent can be given skills from — its own
    # directory (ideally its own git repo). Empty = "_skills" beside the agents,
    # so an existing deployment keeps working without new configuration.
    skills_path: str = ""
    # The slash command that opens the library browser. Configurable because a
    # workspace may already use /skills for something else; the platform's
    # command must be registered under this exact word.
    skills_command: str = "skills"
    # The default agent: the one the unsuffixed keys below belong to, and the one
    # /command/default resolves to when more than one agent is running.
    agent_name: str = "assistant"
    # Slash-command tokens for that default agent, so a single-agent deployment
    # never has to spell its name (CSV, same shape as the per-agent key).
    command_tokens: str = ""
    # Where mm_token_for() looks up dynamic AGENTS_MM_TOKEN__* keys. Explicit
    # (not the class env_file) so tests can point it away from the real .env.
    dotenv_path: str = ".env"

    # Bot-side state.
    data_dir: str = "data"

    # The inventory, said the way a database is usually said: what KIND, which
    # ONE, and WHERE. What `db_name` means follows from the kind — a file path
    # on SQLite, a database name on MongoDB — and `db_url` is where the server
    # is, so it is empty for the backend that has none. Anything else a backend
    # needs goes in the URL, which is where a connection string already carries
    # replica sets, TLS and credentials.
    #
    # "sqlite" is a file under data_dir; "sql" puts the same relational store
    # on a PostgreSQL or MySQL server DB_URL names with its driver
    # (postgresql+asyncpg://…, mysql+asyncmy://…, the driver from the
    # postgres/mysql extra); "mongo" puts the inventory in MongoDB. A server is
    # what a deployment wants when the process should not own state it cannot
    # lose — several replicas, or a pod that can be rescheduled. Note what this does NOT externalise:
    # conversation memory is the runtime's own session files, so a stateless
    # engine still needs those to live somewhere. See docs/storage.md.
    store_backend: str = _SQLITE
    # DB_PATH is the name this had when SQLite was the only option; it still
    # works, so a deployment that set it keeps opening the same file.
    db_name: str = Field(default="", validation_alias=AliasChoices("DB_NAME", "DB_PATH"))
    db_url: str = ""
    # On mongo, a prefix for every collection name — for a database shared
    # with another engine or with an application's own collections. Empty keeps
    # the plain names, so an existing deployment is untouched; a file ignores
    # it, and sql refuses it (a database or schema of its own instead).
    db_collection_prefix: str = ""

    # Files people attach in chat, and files agents send back. Off = attachments
    # are ignored on the way in and no agent gets the send-a-file tool.
    attachments_enabled: bool = True
    attachments_dir: str = ""  # default: {data_dir}/attachments
    # Where the directories agents share live (runtime.shared_dirs names
    # them): one root, a directory per name. Default: {data_dir}/shared.
    shared_dirs_root: str = ""
    attachment_max_mb: float = 20.0  # per file, both directions
    # What one conversation may hold in all, the agent's own files included;
    # past it the oldest files go to make room. 0 = no cap.
    attachment_conversation_max_mb: float = 200.0
    # Days since the conversation's last activity after which its files go,
    # record and all (crucible.attachment_retention). 0 = keep forever.
    attachment_retention_days: int = 14
    # How long the engine remembers having answered a message, so a redelivery
    # (a reconnect replaying recent posts) is not answered twice. Days; a replay
    # arrives within minutes, so this is generous. 0 = keep forever.
    processed_posts_retention_days: int = 7
    # Per-image cap for showing a picture to the runtime directly: model backends
    # reject large inline images, and an oversized one is still readable by path.
    inline_image_max_mb: float = 4.0
    # And what one may unpack to, in millions of pixels: a few kilobytes of PNG
    # can be a canvas the runtime decodes into gigabytes. Above it a picture is
    # held back, its line saying why.
    inline_image_max_megapixels: float = Field(default=40.0, gt=0)
    # What the history a turn is given may hold in all, in characters: the
    # newest messages that fit; the oldest of them is cut to fit, the older
    # ones left out.
    history_max_chars: int = Field(default=24_000, gt=0)
    # What of one message that history shows, in characters: a longer one is
    # cut, its end saying how much is left and — where the agent has
    # read_message — that the tool reads it whole. A bot's answer of blocks
    # can be pages long.
    history_message_max_chars: int = Field(default=8000, gt=0)

    # The runtimes agents run on, by the words a profile's ``runtime.kind``
    # uses, and the one an agent gets when its profile names none. Settings is
    # the boundary where a runtime's name is allowed: the words are chosen
    # here, the drivers behind them by the application.
    default_runtime: str = RUNTIME_PI
    # pi CLI (@earendil-works/pi-coding-agent), assumed on PATH: the path to
    # its binary. The same for the ACP adapters Claude Code and Codex are run
    # through (``claude-agent-acp`` and ``codex-acp``, from the packages of
    # those names), and for Antigravity's own CLI (``agy``).
    pi_bin: str = "pi"
    claude_acp_bin: str = "claude-agent-acp"
    codex_acp_bin: str = "codex-acp"
    antigravity_bin: str = "agy"
    # Where conversation memory lives: default {data_dir}/sessions — a directory
    # per agent, one per conversation in it.
    runtime_session_dir: str = ""
    runtime_timeout: float = 180.0  # fallback when agent.yaml omits runtime.timeout
    runtime_max_concurrent_sessions: int = 4
    # A second bound, per agent. 0 = only the global one. Worth setting once the
    # agents have hosts of their own: the global number then bounds a resource
    # this process no longer owns, and one busy agent should not be able to take
    # every slot from the rest.
    runtime_max_sessions_per_agent: int = 0
    runtime_session_idle_ttl: float = 1800.0
    # Forget a conversation nobody has touched for this many days: its record,
    # the runtime's files for it and the files it received, at startup. 0 =
    # never — memory is kept until somebody deletes it, which is what it always was.
    session_retention_days: int = 0
    # How far a runtime process is confined (crucible.ports.agent.confinement):
    # conversation, agent or off. Per agent: AGENTS_CONFINEMENT__<AGENT> or
    # runtime.confinement in its profile. Under the default mechanism a
    # kernel without Landlock runs every process unconfined, with a warning.
    runtime_confinement: str = "conversation"
    # What holds a confined process to its scope (crucible.confinement):
    # landlock — rules of this machine's kernel on the process — or gvisor — a
    # sandbox per process, whose kernel is gVisor's and not this machine's.
    # gvisor needs runsc on the machine and is never fallen back from: where a
    # sandbox cannot start, no process does.
    runtime_confinement_mechanism: str = "landlock"
    # gVisor's program, by name or path; the directory it is in holds the
    # rest of the release (gvisor-bin/).
    runtime_gvisor_bin: str = "runsc"
    # gVisor's platform (systrap, kvm); empty = gVisor's own default.
    runtime_gvisor_platform: str = ""
    # A sandbox's network: sandbox — gVisor's own stack: the internet, and of
    # this machine only the loopback ports a process is pointed at (needs
    # passt) — or host: this machine's network as it is, no port restricted.
    runtime_gvisor_network: str = "sandbox"
    # The name servers a sandbox with its own network is told (CSV of IPv4
    # addresses). Empty = this machine's that are not on its loopback.
    runtime_gvisor_dns: str = ""
    # TCP ports a confined runtime process may connect to, at any address (CSV):
    # the model's API and the web, on 443 and 80; the engine adds the tool
    # server's own port. More for one agent: runtime.network_ports in its
    # profile. Empty = the network is not restricted. Needs Landlock ABI 4
    # (Linux 6.7); an older Landlock confines the files and leaves the network.
    runtime_network_ports: str = "443,80"
    # Names (or families, ``PREFIX_*``) of the engine's own environment
    # variables every runtime process inherits beside the base set (CSV).
    # Beside it, every RUNTIME_ENV__<AXIS> key — see runtime_env_names().
    runtime_env: str = ""
    # How long a turn waits for a free slot before giving up with "the engine is
    # full". Rarely reached: with eviction on, a full pool gives up its idlest
    # session instead of making the new turn wait for the idle TTL.
    runtime_acquire_timeout_s: float = 120.0
    runtime_evict_idle_on_pressure: bool = True

    # Default LLM provider/model when an agent's agent.yaml omits them (empty =
    # pass no flag, letting pi use its own ~/.pi/agent/settings.json default).
    # `provider` selects pi's backend (--provider, e.g. openai-codex); `model`
    # picks the model within it (--model). A provider needs a model: the runtime
    # refuses a provider without one (a model alone is fine).
    default_provider: str = ""
    default_model: str = ""
    # Models every agent turns to, in order, when its own fails in a way the
    # runtime retries (CSV of provider/model). An agent's runtime.fallback_models
    # replaces it; AGENTS_FALLBACK_MODELS__<AGENT> replaces both.
    default_fallback_models: str = ""

    # Tool SERVER (env: TOOL_ENABLED / TOOL_SERVER_HOST / TOOL_SERVER_PORT) —
    # read grouped via `.tools`. Per-tool settings live with each tool
    # (env TOOL_<TOOL>_*), loaded by the registry — never declared here.
    tool_enabled: bool = True
    tool_server_host: str = "127.0.0.1"
    tool_server_port: int = 8422
    tool_max_grant_s: int = 900
    # The ceiling by gateway, CSV of kind=seconds ("slack=900,mcp=0"); a
    # gateway not named keeps TOOL_MAX_GRANT_S.
    tool_max_grant_s_by_gateway: str = ""
    # The gateways an application builds of its own beside the engine's (CSV
    # of kinds, "kiosk"): what a profile's ``runtime.tools_by_gateway`` and
    # TOOL_MAX_GRANT_S_BY_GATEWAY may name besides the engine's.
    app_gateways: str = ""
    # Who may answer a tool's confirmation card (CSV of platform user ids).
    # Empty = the person whose message started the turn.
    tool_approvers: str = ""
    # How long one call an application granted ahead stays usable, in
    # seconds: a step that waited on a person continues within it.
    tool_call_grant_ttl_s: int = Field(default=86400, gt=0)
    # Where agents reach the tool server, when that is not where it binds. Set
    # when the agents run in containers of their own; empty otherwise.
    tool_public_url: str = ""
    # The model proxy (docs/connections.md "A model on the person's account"):
    # a conversation entitled to a model on a person's connected account calls
    # it through the tool server, which signs the call with the account. Off =
    # such a model is refused. Where each connections provider's accounts are
    # spent: MODEL_PROXY_URL__<PROVIDER> (the base URL the model's request
    # path is appended to) and MODEL_PROXY_AUTH__<PROVIDER> (``bearer``, the
    # default, or the header the token goes in — ``x-api-key``).
    model_proxy_enabled: bool = False
    # How often the MCP servers' tools are compared with their snapshots again
    # (seconds; 0 = only when a server says they changed or the operator reloads).
    mcp_recheck_s: float = Field(default=300.0, ge=0)

    # Agent containers. Off = every agent's runtime is a child process of this
    # one, which is what a deployment made before this existed keeps doing.
    # On = the engine asks each agent's own host to run it instead, over the
    # network, and holds none of the agent's dependencies or credentials itself.
    agent_hosts_enabled: bool = False
    # Where an agent's host is. ``{agent}`` is the agent's name; a per-agent
    # AGENTS_HOST_URL__<AGENT> overrides it for one agent.
    agent_host_url: str = "http://agent-{agent}:8427"
    # How long to wait for a host to accept a connection and answer a spawn.
    agent_host_timeout: float = 30.0

    # Widget callbacks. Binds 0.0.0.0; MM calls back over
    # host.containers.internal. env: INTEGRATIONS_*
    integrations_enabled: bool = True
    integrations_host: str = "0.0.0.0"
    integrations_port: int = 8423
    integrations_public_url: str = ""  # default: http://host.containers.internal:{port}
    # A segment of every callback path. The receiver answers nothing off that
    # path, so only the platform the URL was handed to can click, submit or
    # run a command. Empty = the bare paths and a warning at startup; an
    # application mints one on first start or the operator sets it by hand.
    integrations_secret: str = ""
    integrations_ui_timeout: float = 90.0  # blocking confirm/select: human-answer window

    @field_validator("runtime_confinement")
    @classmethod
    def _confinement_is_a_level(cls, value: str) -> str:
        try:
            return check_confinement_level(value)
        except ValueError as exc:
            raise ValueError(f"RUNTIME_CONFINEMENT: {exc}") from exc

    @field_validator("runtime_confinement_mechanism")
    @classmethod
    def _mechanism_is_one(cls, value: str) -> str:
        try:
            return check_mechanism(value)
        except ValueError as exc:
            raise ValueError(f"RUNTIME_CONFINEMENT_MECHANISM: {exc}") from exc

    @field_validator("runtime_gvisor_network")
    @classmethod
    def _gvisor_network_is_one(cls, value: str) -> str:
        if value not in GVISOR_NETWORKS:
            raise ValueError(f"RUNTIME_GVISOR_NETWORK: {value!r} is not one of {', '.join(GVISOR_NETWORKS)}")
        return value

    @field_validator("runtime_gvisor_dns")
    @classmethod
    def _gvisor_dns_is_addresses(cls, value: str) -> str:
        _gvisor_name_servers(value)
        return value

    @field_validator("app_gateways")
    @classmethod
    def _app_gateways_are_kinds(cls, value: str) -> str:
        _app_gateway_kinds(value)
        return value

    @field_validator("runtime_network_ports")
    @classmethod
    def _network_ports_are_ports(cls, value: str) -> str:
        _checked_ports("RUNTIME_NETWORK_PORTS", value)
        return value

    def confinement_mechanism(self) -> Mechanism:
        """What holds a confined process to its scope, as the settings say:
        Landlock, or a gVisor sandbox per process that keeps what it needs
        while it runs under ``{data_dir}/sandboxes``."""
        if self.runtime_confinement_mechanism != GVisor.name:
            return Landlock()
        return GVisor(
            work_dir=(Path(self.data_dir) / "sandboxes").resolve(),
            program=self.runtime_gvisor_bin,
            platform=self.runtime_gvisor_platform,
            network=self.runtime_gvisor_network,  # type: ignore[arg-type]
            dns=_gvisor_name_servers(self.runtime_gvisor_dns),
        )

    def confined_network_ports(self) -> tuple[int, ...]:
        """The TCP ports a confined process may connect to, from
        RUNTIME_NETWORK_PORTS, each once, in order; () = the network is not
        restricted."""
        return _checked_ports("RUNTIME_NETWORK_PORTS", self.runtime_network_ports)

    @field_validator("default_fallback_models")
    @classmethod
    def _fallback_models_are_refs(cls, value: str) -> str:
        _checked_model_refs("DEFAULT_FALLBACK_MODELS", value)
        return value

    @field_validator("runtime_env")
    @classmethod
    def _runtime_env_names_are_safe(cls, value: str) -> str:
        _checked_env_names("RUNTIME_ENV", value, cls.APP_SECRET_PREFIXES)
        return value

    @field_validator("reaction_commands")
    @classmethod
    def _reaction_commands_are_a_map(cls, value: str) -> str:
        _checked_reaction_commands("REACTION_COMMANDS", value)
        return value

    @model_validator(mode="after")
    def _a_provider_names_a_model(self) -> Settings:
        check_provider_has_model(self.default_provider, self.default_model, "DEFAULT_PROVIDER", "DEFAULT_MODEL")
        return self

    @field_validator("default_runtime")
    @classmethod
    def _default_runtime_is_a_runtime(cls, value: str) -> str:
        word = value.strip().lower()
        if word not in RUNTIME_KINDS:
            raise ValueError(f"DEFAULT_RUNTIME: {value!r} is not one of {', '.join(RUNTIME_KINDS)}")
        return word

    @field_validator("dm_replies")
    @classmethod
    def _dm_replies_is_a_place(cls, value: str) -> str:
        return _checked_dm_replies("DM_REPLIES", value)

    @field_validator("tool_trace_after")
    @classmethod
    def _tool_trace_after_is_known(cls, value: str) -> str:
        word = value.strip().lower()
        if word not in TRACE_AFTER:
            raise ValueError(f"TOOL_TRACE_AFTER: {value!r} is not one of {', '.join(TRACE_AFTER)}")
        return word

    @field_validator("stop_command")
    @classmethod
    def _stop_command_is_a_word(cls, value: str) -> str:
        word = value.strip().lstrip("/")
        if word and not re.fullmatch(r"[a-z][a-z0-9_-]*", word):
            raise ValueError(f"STOP_COMMAND: {value!r} is not a command word (lowercase letters, digits, _ or -)")
        return word

    @model_validator(mode="after")
    def _a_conversation_holds_at_least_one_file(self) -> Settings:
        cap = self.attachment_conversation_max_mb
        if cap < 0 or 0 < cap < self.attachment_max_mb:
            raise ValueError(
                f"ATTACHMENT_CONVERSATION_MAX_MB ({cap:g}) must be 0 (no cap) or at least "
                f"ATTACHMENT_MAX_MB ({self.attachment_max_mb:g}): a conversation has to hold the one file "
                "it just received"
            )
        return self

    @model_validator(mode="after")
    def _runtime_env_axes_are_safe(self) -> Settings:
        # Checked as the settings load, like every other value, rather than
        # when the first process is built.
        self.runtime_env_names()
        return self

    @field_validator("integrations_secret")
    @classmethod
    def _secret_is_path_safe(cls, value: str) -> str:
        if value and not RECEIVER_SECRET_RE.fullmatch(value):
            raise ValueError(
                "INTEGRATIONS_SECRET must be at least 16 characters of letters, "
                "digits, '-' or '_': it is a segment of a URL"
            )
        return value

    @model_validator(mode="after")
    def _human_waits_end_before_the_call_deadline(self) -> Settings:
        limit = TOOL_CALL_DEADLINE_S - _DEADLINE_MARGIN_S
        if self.integrations_ui_timeout >= limit:
            raise ValueError(
                f"INTEGRATIONS_UI_TIMEOUT must be below {limit:.0f}s: the runtime's "
                f"tool extension gives up on a call after {TOOL_CALL_DEADLINE_S:.0f}s, "
                "and a confirmation answered after that would run a call the model "
                "was already told had failed"
            )
        return self

    # The widget under a reply that lists the tools the turn ran (env:
    # TOOL_TRACE_*). It shows arguments and outcomes, never results, and needs
    # interactivity — with it off there is nothing to route the click to.
    # Retention is in days of the trace's own age; 0 keeps every one.
    tool_trace_enabled: bool = True
    tool_trace_retention_days: int = 14
    # The ledger of what turns cost (the budgets read today's rows): rows older
    # than this many days go at startup; 0 keeps every one.
    usage_retention_days: int = 90
    # What becomes of the progress message when the turn ends: `nothing` — it
    # is deleted and the reply stands alone, and no record of the calls is
    # kept for it (an http turn's record is written either way); `button` —
    # it settles into the button that opens the list, backed by the record.
    tool_trace_after: str = "nothing"

    # Scheduled and recurring work (env: SCHEDULER_*) — read grouped via
    # `.scheduler`. Off means the ticker never starts and no agent is offered
    # the scheduling tools; a health check then says "off", not "broken".
    scheduler_enabled: bool = True
    scheduler_tick_s: float = 20.0
    # Where "09:00" is, for tasks that do not name a zone of their own. The
    # container has no local time to inherit: it runs in UTC.
    scheduler_timezone: str = "UTC"
    scheduler_max_concurrent: int = 2  # scheduled runs at once (the runtime allows 4 sessions)
    scheduler_run_deadline_s: float = 900.0  # stop WAITING on a run after this
    scheduler_startup_grace_s: float = 60.0  # let the gateways log in before catching up
    scheduler_max_failures: int = 5  # then pause the task and say so
    scheduler_max_tasks_per_agent: int = 50
    scheduler_max_tasks_per_conversation: int = 20
    scheduler_drain_s: float = 0.0  # 0 = cancel runs in flight at once, as before
    scheduler_task_retention_days: int = 30  # a finished one-off stays listed this long, then goes with its runs
    # The slash command that browses tasks, configurable for the same reason
    # SKILLS_COMMAND is: a workspace may already use the word.
    tasks_command: str = "tasks"

    log_level: str = "INFO"
    # Whether a person's message into a conversation whose turn is running
    # joins that turn — read by the model before its next call, answered in
    # it — instead of waiting for the next one (chat gateways) or being
    # refused with 409 (http). One the turn ends without reading runs next.
    join_running_turns: bool = False
    # Whether a channel's conversation — the channel, a thread in it — is kept
    # per person who speaks to the agent there (``AuthorKey``): their
    # own session, what the model learned with their rights theirs alone; the
    # thread's replies reach it as context either way. Off: one session per
    # thread, as before. Turn it on where an agent acts with people's own
    # credentials.
    channel_conversation_per_author: bool = False
    # How often (seconds) the engine's state — sessions alive and busy, turns
    # waiting — is told as telemetry; 0 = never.
    telemetry_state_s: float = Field(default=60.0, ge=0)

    def enabled_agent_names(self) -> list[str] | None:
        """Parsed agents_enabled; None means "all agents found in the repo"."""
        names = [name.strip() for name in self.agents_enabled.split(",") if name.strip()]
        return names or None

    def mm_token_for(self, agent: str) -> str:
        """Per-agent bot token: AGENTS_MM_TOKEN__<AGENT> (env or .env), with
        MATTERMOST_TOKEN as the fallback for the default agent only. Tokens are
        dynamic per-agent keys, which pydantic-settings can't model as fields."""
        key = f"AGENTS_MM_TOKEN__{agent.upper().replace('-', '_')}"
        token = os.environ.get(key) or self._dotenv.get(key) or ""
        if token:
            return token
        if agent == self.agent_name:
            return self.mattermost_token
        return ""

    def slack_tokens_for(self, agent: str) -> tuple[str, str]:
        """(bot_token, app_token) for an agent's Slack gateway, or ("", "") if not
        configured. Per-agent AGENTS_SLACK_BOT_TOKEN__<AGENT> /
        AGENTS_SLACK_APP_TOKEN__<AGENT>, with the global slack_bot_token/
        slack_app_token as the default agent's fallback. Both must be present."""
        up = agent.upper().replace("-", "_")
        bot = self._token(f"AGENTS_SLACK_BOT_TOKEN__{up}")
        app = self._token(f"AGENTS_SLACK_APP_TOKEN__{up}")
        if bot and app:
            return bot, app
        if agent == self.agent_name and self.slack_bot_token and self.slack_app_token:
            return self.slack_bot_token, self.slack_app_token
        return "", ""

    def dm_replies_for(self, agent: str) -> str:
        """Where one agent answers a top-level direct message:
        AGENTS_DM_REPLIES__<AGENT>, else DM_REPLIES."""
        key = f"AGENTS_DM_REPLIES__{agent.upper().replace('-', '_')}"
        raw = self._override(key)
        return _checked_dm_replies(key, raw) if raw is not None else self.dm_replies

    def slack_agent_sessions_for(self, agent: str) -> bool:
        """Whether one agent's Slack bot is an agent in Slack's panel:
        AGENTS_SLACK_AGENT_SESSIONS__<AGENT>, else SLACK_AGENT_SESSIONS."""
        key = f"AGENTS_SLACK_AGENT_SESSIONS__{agent.upper().replace('-', '_')}"
        raw = self._override(key)
        return _checked_bool(key, raw) if raw is not None else self.slack_agent_sessions

    def reaction_commands_for(self, agent: str) -> dict[str, str]:
        """The emoji -> command map of one agent: AGENTS_REACTION_COMMANDS__<AGENT>
        (env or .env), with the global REACTION_COMMANDS as the default agent's
        fallback only. ValueError, naming the key, for an entry that is not
        emoji=command."""
        key = f"AGENTS_REACTION_COMMANDS__{agent.upper().replace('-', '_')}"
        raw = self._override(key)
        if raw is not None:
            return _checked_reaction_commands(key, raw)
        if agent == self.agent_name:
            return _checked_reaction_commands("REACTION_COMMANDS", self.reaction_commands)
        return {}

    def agent_host_for(self, agent: str) -> tuple[str, str]:
        """(url, token) of the host that runs this agent, or ("", "") when it
        runs here. The token is a dynamic per-agent key written when the agent's
        container is created; without one there is no host, whatever the URL
        says — a host that would accept anybody is not one we will talk to."""
        if not self.agent_hosts_enabled:
            return "", ""
        up = agent.upper().replace("-", "_")
        token = self._token(f"AGENTS_HOST_TOKEN__{up}")
        if not token:
            return "", ""
        url = self._token(f"AGENTS_HOST_URL__{up}") or self.agent_host_url.format(
            agent=agent
        )
        return url, token

    def gateways_for(self, agent: str) -> tuple[str, ...]:
        """The gateways an agent is reached through, in the order written:
        AGENTS_GATEWAY__<AGENT> (env/.env, CSV), else the global `gateway`. The
        first is the agent's default — where a turn the engine starts goes.
        Repeats are dropped; an empty list is the default gateway alone."""
        raw = self._token(f"AGENTS_GATEWAY__{agent.upper().replace('-', '_')}") or self.gateway
        kinds: list[str] = []
        for kind in (part.strip().lower() for part in raw.split(",")):
            if kind and kind not in kinds:
                kinds.append(kind)
        return tuple(kinds) or (self.gateway,)

    def gateway_for(self, agent: str) -> str:
        """The agent's default gateway: the first of ``gateways_for``."""
        return self.gateways_for(agent)[0]

    def inherited_env_for(self, agent: str) -> tuple[str, ...] | None:
        """Per-agent override of the environment names it inherits:
        AGENTS_ENV__<AGENT> (CSV, env or .env). None = unset (keep the
        agent.yaml list); a set value, even empty, replaces it. ValueError,
        naming the key, for a name no process may inherit."""
        key = f"AGENTS_ENV__{agent.upper().replace('-', '_')}"
        names = self._csv_override(key)
        if names is not None:
            _checked_env_names(key, ",".join(names), self.APP_SECRET_PREFIXES)
        return names

    def runtime_env_names(self) -> tuple[str, ...]:
        """Names (or globs) of the engine's own environment variables every
        runtime process inherits, beside the base set: RUNTIME_ENV plus every
        RUNTIME_ENV__<AXIS> key. The one family of keys that is not per agent
        (docs/configuration.md): each piece of a deployment that puts a
        variable into the engine's environment for the agents' sake — a
        browser's address, a broker's — declares it under a key of its own,
        because compose overlays cannot merge one list. The environment
        overrides the .env file key by key, as for every other setting."""
        names = list(_checked_env_names("RUNTIME_ENV", self.runtime_env, self.APP_SECRET_PREFIXES))
        axes = {**self._dotenv, **os.environ}
        for key in sorted(k for k in axes if k.startswith("RUNTIME_ENV__")):
            names += _checked_env_names(key, axes[key], self.APP_SECRET_PREFIXES)
        return tuple(dict.fromkeys(names))

    def _csv_override(self, key: str) -> tuple[str, ...] | None:
        raw = self._override(key)
        if raw is None:
            return None
        return tuple(s.strip() for s in raw.split(",") if s.strip())

    def _override(self, key: str) -> str | None:
        """A dynamic key's raw value — the environment first, then the .env
        file — or None when neither sets it. Unlike ``_token``, tells "set and
        empty" from "unset": for an override, empty is an answer."""
        raw = os.environ.get(key)
        if raw is None:
            raw = self._dotenv.get(key)
        return raw

    def confinement_for(self, agent: str) -> str | None:
        """Per-agent confinement level from config: AGENTS_CONFINEMENT__<AGENT>
        (env or .env). None = unset (the profile's, else RUNTIME_CONFINEMENT).
        ValueError, naming the key, for a value that is not a level."""
        key = f"AGENTS_CONFINEMENT__{agent.upper().replace('-', '_')}"
        value = os.environ.get(key) or self._dotenv.get(key) or None
        if value is not None:
            try:
                check_confinement_level(value)
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from exc
        return value

    def default_fallback_model_refs(self) -> tuple[str, ...]:
        """DEFAULT_FALLBACK_MODELS as references (checked as the settings load)."""
        return _checked_model_refs("DEFAULT_FALLBACK_MODELS", self.default_fallback_models)

    def fallback_models_for(self, agent: str) -> tuple[str, ...] | None:
        """Per-agent fallback models: AGENTS_FALLBACK_MODELS__<AGENT> (CSV, env
        or .env). None = unset; a set value, even empty, replaces the profile's
        list (empty = no fallback). ValueError, naming the key, for one that is
        not provider/model."""
        key = f"AGENTS_FALLBACK_MODELS__{agent.upper().replace('-', '_')}"
        refs = self._csv_override(key)
        if refs is not None:
            _checked_model_refs(key, ",".join(refs))
        return refs

    def model_env_for(self, agent: str) -> dict[str, str]:
        """The model endpoint one agent's processes are given instead of the
        deployment's: ``AGENTS_LLM_BASE_URL__<AGENT>``,
        ``AGENTS_LLM_API_KEY__<AGENT>``, ``AGENTS_LLM_MODEL__<AGENT>`` (env or
        .env, the per-agent family's shape), each replacing the ``LLM_*`` of
        the same name for that agent alone — so a key for a model one agent
        answers with is in that agent's environment and in no other's. Only
        the keys set; {} when the agent runs on the deployment's endpoint."""
        up = agent.upper().replace("-", "_")
        return {
            name: value
            for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
            if (value := self._token(f"AGENTS_{name}__{up}"))
        }

    def skills_for(self, agent: str) -> tuple[str, ...] | None:
        """Per-agent skills override: AGENTS_SKILLS__<AGENT> (CSV, env or .env).
        None means the key is unset (keep the agent.yaml list); a set value — even
        empty — REPLACES it (empty => the agent gets no skills). Unlike _token(),
        this distinguishes "unset" from "set to empty"."""
        return self._csv_override(f"AGENTS_SKILLS__{agent.upper().replace('-', '_')}")

    def command_tokens_for(self, agent: str) -> tuple[str, ...]:
        """Verification tokens of the slash commands this agent accepts:
        AGENTS_COMMAND_TOKENS__<AGENT> (CSV — one command, one token), with
        COMMAND_TOKENS as the fallback for the default agent only, the same rule
        the bot tokens follow. Empty = commands are disabled for the agent and
        its endpoint refuses everything."""
        raw = self._token(f"AGENTS_COMMAND_TOKENS__{agent.upper().replace('-', '_')}")
        if not raw and agent == self.agent_name:
            raw = self.command_tokens
        return tuple(t.strip() for t in raw.split(",") if t.strip())

    def ws_services(self) -> dict[str, tuple[str, tuple[str, ...] | None]]:
        """Client services allowed on the ws gateway hub: name -> (bearer token,
        agent allowlist or None). Dynamic keys, like the per-agent tokens:
        WS_SERVICE_TOKEN__<NAME> registers a service (value = its token);
        WS_SERVICE_AGENTS__<NAME> (CSV) restricts which agents it may address —
        unset = every ws agent, set-but-empty = none. The service name is the
        key suffix, lower-cased with '_' back to '-' (mirroring the agent-key
        transform)."""
        return self._dynamic_callers("WS_SERVICE_TOKEN__", "WS_SERVICE_AGENTS__")

    def http_callers(self) -> dict[str, tuple[str, tuple[str, ...] | None]]:
        """Programs allowed to call the http gateway: name -> (bearer token,
        agent allowlist or None), from HTTP_CALLER_TOKEN__<NAME> and
        HTTP_CALLER_AGENTS__<NAME> — the same shape as the ws services."""
        return self._dynamic_callers("HTTP_CALLER_TOKEN__", "HTTP_CALLER_AGENTS__")

    def ws_service_deltas(self) -> dict[str, Deltas]:
        """What each ws service may be granted live when its hello asks:
        WS_SERVICE_DELTAS__<NAME> (CSV of ``text``, ``thoughts``; env or .env)
        — the text as the model writes it, the model's reasoning as it thinks
        — and WS_SERVICE_TOOL_OUTPUT__<NAME> true: what the runtime's built-in
        tools did (``Deltas.tool_output``), a result, where a value the agent
        was granted could surface. Unset or empty = none: off unless the
        operator says. Only services with a token are read. ValueError, naming
        the key, for another word or a value that is not a boolean."""
        allowed: dict[str, Deltas] = {}
        for name, suffix, _token in self._registered_callers("WS_SERVICE_TOKEN__"):
            key = f"WS_SERVICE_DELTAS__{suffix}"
            words = set(self._csv_override(key) or ())
            unknown = sorted(words - set(DELTAS_WORDS))
            if unknown:
                raise ValueError(f"{key}: {', '.join(unknown)} is not one of {', '.join(DELTAS_WORDS)}")
            output_key = f"WS_SERVICE_TOOL_OUTPUT__{suffix}"
            raw_output = self._override(output_key)
            granted = Deltas(
                text=DELTAS_TEXT in words, thoughts=DELTAS_THOUGHTS in words,
                tool_output=raw_output is not None and _checked_bool(output_key, raw_output),
            )
            if granted:
                allowed[name] = granted
        return allowed

    def ws_service_roots(self) -> dict[str, tuple[str, ...]]:
        """The folders a ws service's message may name for the agent to work
        in (``cwd``): WS_SERVICE_ROOTS__<NAME>, absolute paths separated by
        the system's path separator (``:``; ``;`` on Windows). Unset = the
        service may name none. ValueError, naming the key, for a relative one."""
        return self._roots("WS_SERVICE_TOKEN__", "WS_SERVICE_ROOTS__")

    def http_caller_roots(self) -> dict[str, tuple[str, ...]]:
        """The same for an http caller's turn body: HTTP_CALLER_ROOTS__<NAME>."""
        return self._roots("HTTP_CALLER_TOKEN__", "HTTP_CALLER_ROOTS__")

    def _roots(self, token_prefix: str, roots_prefix: str) -> dict[str, tuple[str, ...]]:
        roots: dict[str, tuple[str, ...]] = {}
        for name, suffix, _token in self._registered_callers(token_prefix):
            key = f"{roots_prefix}{suffix}"
            paths = tuple(p.strip() for p in (self._override(key) or "").split(os.pathsep) if p.strip())
            relative = [p for p in paths if not Path(p).is_absolute()]
            if relative:
                raise ValueError(f"{key}: a root must be an absolute path, not {relative[0]!r}")
            if paths:
                roots[name] = paths
        return roots

    def _registered_callers(self, token_prefix: str) -> list[tuple[str, str, str]]:
        """(name, key suffix, token) of every service or caller registered
        under ``token_prefix`` with a token: the name is the suffix
        lower-cased with '_' back to '-' (mirroring the agent-key transform).
        ValueError, naming the key, for a name with ':'."""
        merged = {**self._dotenv, **os.environ}
        registered: list[tuple[str, str, str]] = []
        for key, token in merged.items():
            if not key.startswith(token_prefix) or not token:
                continue
            suffix = key[len(token_prefix):]
            name = suffix.lower().replace("_", "-")
            if ":" in name:
                # The name is the realm, and the realm is the prefix of every
                # conversation key (`realm:conversation`): a colon in it
                # would make the key unreadable from the other end.
                raise ValueError(f"{key}: a caller's name must not contain ':'")
            registered.append((name, suffix, token))
        return registered

    def _dynamic_callers(
        self, token_prefix: str, agents_prefix: str
    ) -> dict[str, tuple[str, tuple[str, ...] | None]]:
        callers: dict[str, tuple[str, tuple[str, ...] | None]] = {}
        for name, suffix, token in self._registered_callers(token_prefix):
            raw_allow = self._override(f"{agents_prefix}{suffix}")
            allow = (
                None
                if raw_allow is None
                else tuple(a.strip() for a in raw_allow.split(",") if a.strip())
            )
            callers[name] = (token, allow)
        return callers

    def _token(self, key: str) -> str:
        return os.environ.get(key) or self._dotenv.get(key) or ""

    def mcp_values(self) -> dict[str, str]:
        """What a ``${NAME}`` in an MCP server's entry is filled from: the
        engine's process environment, then the ``.env`` beside it — the same
        two places every other secret setting is read from (``docs/mcp.md``)."""
        return {**self._dotenv, **os.environ}

    @cached_property
    def _dotenv(self) -> dict[str, str]:
        if not self.dotenv_path or not Path(self.dotenv_path).exists():
            return {}
        return {k: v for k, v in dotenv_values(self.dotenv_path).items() if v is not None}

    def app_gateway_kinds(self) -> tuple[str, ...]:
        """APP_GATEWAYS, as gateway kinds (checked when the settings load)."""
        return _app_gateway_kinds(self.app_gateways)

    @property
    def tools(self) -> ToolSettings:
        return ToolSettings(
            enabled=self.tool_enabled,
            server_host=self.tool_server_host,
            server_port=self.tool_server_port,
            max_grant_s=self.tool_max_grant_s,
            max_grant_s_by_gateway=_seconds_by_gateway(self.tool_max_grant_s_by_gateway, self.app_gateway_kinds()),
            approvers=tuple(a.strip() for a in self.tool_approvers.split(",") if a.strip()),
            call_grant_ttl_s=self.tool_call_grant_ttl_s,
            public_url=self.tool_public_url,
            model_proxy_enabled=self.model_proxy_enabled,
        )

    def model_proxy_upstreams(self) -> dict[str, ModelUpstream]:
        """Where the model proxy spends each connections provider's accounts:
        MODEL_PROXY_URL__<PROVIDER> names the base URL, MODEL_PROXY_AUTH__<PROVIDER>
        how the token is presented (``bearer`` unless set). The provider is the
        key suffix, lower-cased with '_' back to '-', as the callers' names."""
        merged = {**self._dotenv, **os.environ}
        upstreams: dict[str, ModelUpstream] = {}
        for key, url in merged.items():
            if not key.startswith("MODEL_PROXY_URL__") or not url.strip():
                continue
            suffix = key[len("MODEL_PROXY_URL__"):]
            auth = (self._override(f"MODEL_PROXY_AUTH__{suffix}") or AUTH_BEARER).strip().lower()
            upstreams[suffix.lower().replace("_", "-")] = ModelUpstream(url=url.strip(), auth=auth)
        return upstreams

    @property
    def integrations(self) -> IntegrationsSettings:
        if self.integrations_public_url == "auto":
            # Detect the host's LAN IP so a containerized Mattermost can reach the
            # receiver when host.containers.internal isn't routable. Resolved at
            # startup (the host IP may change); keep that subnet in MM's
            # AllowedUntrustedInternalConnections.
            url = f"http://{_detect_lan_ip()}:{self.integrations_port}"
        else:
            url = (
                self.integrations_public_url
                or f"http://host.containers.internal:{self.integrations_port}"
            )
        return IntegrationsSettings(
            enabled=self.integrations_enabled,
            host=self.integrations_host,
            port=self.integrations_port,
            public_url=url,
            secret=self.integrations_secret,
            ui_timeout=self.integrations_ui_timeout,
        )

    @property
    def resolved_db_name(self) -> str | Path:
        """Which inventory to open: a path on SQLite, a database name on Mongo.

        Unset, the application's own STORE_NAME answers for both — under
        data_dir and with a suffix for the file, bare for the database.
        """
        if self.db_name:
            return Path(self.db_name) if self.store_backend == _SQLITE else self.db_name
        if self.store_backend == _SQLITE:
            return Path(self.data_dir) / f"{self.STORE_NAME}.db"
        return self.STORE_NAME

    @property
    def resolved_session_dir(self) -> Path:
        if self.runtime_session_dir:
            return Path(self.runtime_session_dir)
        return Path(self.data_dir) / "sessions"

    @property
    def resolved_homes_dir(self) -> Path:
        """Where a runtime keeps its own files for an agent — a login, settings,
        transcripts: ``{data_dir}/homes/<agent>/<runtime>``, a home per agent per
        runtime (``runtimes.common.homes``). Beside the conversation memory the
        engine keeps itself, in the same volume."""
        return Path(self.data_dir) / "homes"

    @property
    def former_session_dir(self) -> Path | None:
        """Where conversation memory lived before v0.62.0, when the directory
        carried the runtime's name — for ``prepare_runtime_storage`` to move it
        once. None when the operator names the directory: that move is theirs."""
        if self.runtime_session_dir:
            return None
        return Path(self.data_dir) / "pi-sessions"

    @property
    def scheduler(self) -> SchedulerSettings:
        return SchedulerSettings(
            enabled=self.scheduler_enabled,
            tick_s=self.scheduler_tick_s,
            timezone=self.scheduler_timezone,
            max_concurrent=self.scheduler_max_concurrent,
            run_deadline_s=self.scheduler_run_deadline_s,
            startup_grace_s=self.scheduler_startup_grace_s,
            max_failures=self.scheduler_max_failures,
            max_tasks_per_agent=self.scheduler_max_tasks_per_agent,
            max_tasks_per_conversation=self.scheduler_max_tasks_per_conversation,
            drain_s=self.scheduler_drain_s,
            task_retention_days=self.scheduler_task_retention_days,
        )

    @property
    def attachment_max_bytes(self) -> int:
        return int(self.attachment_max_mb * 1024 * 1024)

    @property
    def attachment_conversation_max_bytes(self) -> int:
        return int(self.attachment_conversation_max_mb * 1024 * 1024)

    @property
    def resolved_shared_dirs_root(self) -> Path:
        """Where the directories agents share live: one per name under it. An
        absolute path: it is handed to processes whose working directory is
        not this one, and named to the kernel."""
        root = Path(self.shared_dirs_root) if self.shared_dirs_root else Path(self.data_dir) / "shared"
        return root.resolve()

    @property
    def resolved_attachments_dir(self) -> Path:
        """Where incoming files land. Under data_dir by default, so a deployment
        keeps them in the same volume as the rest of the engine's state."""
        if self.attachments_dir:
            return Path(self.attachments_dir)
        return Path(self.data_dir) / "attachments"

    @property
    def resolved_skills_path(self) -> Path:
        """The shared skill library. Its own directory when configured; otherwise
        ``_skills`` beside the agents, which needs no deployment change."""
        if self.skills_path:
            return Path(self.skills_path)
        return Path(self.agents_path or ".") / "_skills"

    @property
    def resolved_mcp_path(self) -> Path:
        """The MCP servers the deployment declares (``docs/mcp.md``): ``_mcp``
        beside the agents, one YAML and one snapshot per server."""
        return Path(self.agents_path or ".") / "_mcp"  # crucible.mcp.library.MCP_DIR


def load_settings() -> Settings:
    """Build a Settings instance from the current environment / .env."""
    return Settings()
