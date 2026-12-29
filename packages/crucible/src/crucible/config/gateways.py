# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The settings of the ways in: Mattermost and Slack, the ws and http hubs
with the services and callers registered on them, how a conversation is kept
and answered, the command words, and the replicas an engine shares its
conversations with.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from pydantic import Field, field_validator

from crucible.config.base import SettingsPart
from crucible.config.checks import (
    checked_bool,
    checked_dm_replies,
    checked_reaction_commands,
)
from crucible.ports.agent.runtime import Deltas

# The deltas a ws service may be allowed (WS_SERVICE_DELTAS__<NAME>).
DELTAS_TEXT = "text"
DELTAS_THOUGHTS = "thoughts"
DELTAS_WORDS = (DELTAS_TEXT, DELTAS_THOUGHTS)


class GatewayPart(SettingsPart):
    """Chat platforms, the hubs, conversations, command words and replicas."""

    # Which chat gateway an agent runs on ("mattermost" | "slack" | "ws" | "http"). The
    # default for all agents; override per agent with AGENTS_GATEWAY__<AGENT>.
    gateway: str = "mattermost"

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

    # -- Mattermost and Slack ------------------------------------------------------

    # Mattermost gateway.
    mattermost_url: str = "http://localhost:8065"
    mattermost_token: str = ""
    mm_max_post_chars: int = 16000  # chunk threshold; MM MaxPostSize default 16383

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

    def slack_agent_sessions_for(self, agent: str) -> bool:
        """Whether one agent's Slack bot is an agent in Slack's panel:
        AGENTS_SLACK_AGENT_SESSIONS__<AGENT>, else SLACK_AGENT_SESSIONS."""
        key = f"AGENTS_SLACK_AGENT_SESSIONS__{agent.upper().replace('-', '_')}"
        raw = self._override(key)
        return checked_bool(key, raw) if raw is not None else self.slack_agent_sessions

    # Where a top-level direct message is answered, on Mattermost and Slack
    # alike: `top` — at the top of the DM, as before; `thread` — in a thread
    # under the person's message (where a Slack agent session lives). The
    # conversation is the DM either way. Per agent: AGENTS_DM_REPLIES__<AGENT>.
    dm_replies: str = "top"

    @field_validator("dm_replies")
    @classmethod
    def _dm_replies_is_a_place(cls, value: str) -> str:
        return checked_dm_replies("DM_REPLIES", value)

    def dm_replies_for(self, agent: str) -> str:
        """Where one agent answers a top-level direct message:
        AGENTS_DM_REPLIES__<AGENT>, else DM_REPLIES."""
        key = f"AGENTS_DM_REPLIES__{agent.upper().replace('-', '_')}"
        raw = self._override(key)
        return checked_dm_replies(key, raw) if raw is not None else self.dm_replies

    # -- conversations -------------------------------------------------------------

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

    # What the history a turn is given may hold in all, in characters: the
    # newest messages that fit; the oldest of them is cut to fit, the older
    # ones left out.
    history_max_chars: int = Field(default=24_000, gt=0)
    # What of one message that history shows, in characters: a longer one is
    # cut, its end saying how much is left and — where the agent has
    # read_message — that the tool reads it whole. A bot's answer of blocks
    # can be pages long.
    history_message_max_chars: int = Field(default=8000, gt=0)

    # Per-image cap for showing a picture to the runtime directly: model backends
    # reject large inline images, and an oversized one is still readable by path.
    inline_image_max_mb: float = 4.0
    # And what one may unpack to, in millions of pixels: a few kilobytes of PNG
    # can be a canvas the runtime decodes into gigabytes. Above it a picture is
    # held back, its line saying why.
    inline_image_max_megapixels: float = Field(default=40.0, gt=0)

    # -- command words -------------------------------------------------------------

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

    @field_validator("reaction_commands")
    @classmethod
    def _reaction_commands_are_a_map(cls, value: str) -> str:
        checked_reaction_commands("REACTION_COMMANDS", value)
        return value

    def reaction_commands_for(self, agent: str) -> dict[str, str]:
        """The emoji -> command map of one agent: AGENTS_REACTION_COMMANDS__<AGENT>
        (env or .env), with the global REACTION_COMMANDS as the default agent's
        fallback only. ValueError, naming the key, for an entry that is not
        emoji=command."""
        key = f"AGENTS_REACTION_COMMANDS__{agent.upper().replace('-', '_')}"
        raw = self._override(key)
        if raw is not None:
            return checked_reaction_commands(key, raw)
        if agent == self.agent_name:
            return checked_reaction_commands("REACTION_COMMANDS", self.reaction_commands)
        return {}

    # The command word that stops the agent's turn in flight in the conversation
    # it is typed in — as a slash command on Mattermost and Slack, or a reaction
    # mapped to it. Without the slash; empty = no such command (the ws `cancel`
    # frame and the http `/cancel` route stop a turn regardless).
    stop_command: str = "stop"

    @field_validator("stop_command")
    @classmethod
    def _stop_command_is_a_word(cls, value: str) -> str:
        word = value.strip().lstrip("/")
        if word and not re.fullmatch(r"[a-z][a-z0-9_-]*", word):
            raise ValueError(f"STOP_COMMAND: {value!r} is not a command word (lowercase letters, digits, _ or -)")
        return word

    # The slash command that opens the library browser. Configurable because a
    # workspace may already use /skills for something else; the platform's
    # command must be registered under this exact word.
    skills_command: str = "skills"

    # The slash command that browses tasks, configurable for the same reason
    # SKILLS_COMMAND is: a workspace may already use the word.
    tasks_command: str = "tasks"

    # Slash-command tokens for the default agent (AGENT_NAME), so a single-agent deployment
    # never has to spell its name (CSV, same shape as the per-agent key).
    command_tokens: str = ""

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

    # -- the ws and http hubs ------------------------------------------------------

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
                tool_output=raw_output is not None and checked_bool(output_key, raw_output),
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

    # -- replicas ------------------------------------------------------------------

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
