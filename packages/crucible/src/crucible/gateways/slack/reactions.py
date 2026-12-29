# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SlackReactions: an emoji on a message as a command, over the socket.

The third door to a command on Slack, beside the slash command and the message
shortcut: a ``reaction_added`` event whose emoji the agent's map names runs the
mapped command in the conversation of the message under it, through the same
``invoke_command`` a shortcut uses. The event carries neither the message's
text nor its thread, so the message is read back first (one call); without
the scope for that the command still runs, pointed at the thread alone.
"""

import logging
from collections.abc import Callable
from typing import Any

from slack_bolt.async_app import AsyncApp
from slack_sdk.errors import SlackApiError

from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.reactions import (
    Reaction,
    ReactionCommands,
    quoted_message,
    reacted_by_an_agent,
)
from crucible.gateways.slack.client import fetch_message
from crucible.gateways.slack.events import (
    EVENT_REACTION_ADDED,
    conversation_of,
    is_direct_channel,
    parse_reaction,
)
from crucible.gateways.slack.message_text import message_text
from crucible.interactions.results import TURN_STOP_ANSWERS
from crucible.ports.chat.client import ChatClient, WhisperedNotices
from crucible.ports.chat.directory import AgentDirectory
from crucible.ports.chat.flow import TurnStop
from crucible.ports.chat.gateway import GATEWAY_SLACK
from crucible.ports.chat.types import ConversationRef

logger = logging.getLogger(__name__)


class SlackReactions:
    """The reactions of one Slack app that are commands."""

    def __init__(
        self,
        app: AsyncApp,
        dispatcher: GatewayDispatcher,
        chat: ChatClient,
        *,
        agent: str,
        reaction_commands: ReactionCommands,
        own_user_id: Callable[[], str],
        directory: AgentDirectory | None = None,
        dm_thread: bool = False,
    ) -> None:
        self._app = app
        self._dispatcher = dispatcher
        self._chat = chat
        self._agent = agent
        self._reaction_commands = reaction_commands
        self._dm_thread = dm_thread
        # Learned at login, after this is built — so asked for, not copied.
        self._own_user_id = own_user_id
        self._directory = directory

    def register(self) -> None:
        self._app.event(EVENT_REACTION_ADDED)(self._on_reaction)

    async def _on_reaction(self, event: dict) -> None:
        try:
            reaction = parse_reaction(event)
            if reaction is not None:
                await self.handle_reaction(reaction)
        except Exception:
            logger.exception("failed to handle Slack reaction")

    async def handle_reaction(self, reaction: Reaction) -> None:
        command = self._reaction_commands.by_emoji.get(reaction.emoji)
        if command is None:
            return
        reactor = await self._chat.get_user_profile(reaction.user_id)
        if reacted_by_an_agent(reaction.user_id, self._own_user_id(), self._directory, reactor):
            return
        message = await self._message(reaction)
        conversation_id, kind, thread_root = conversation_of(
            reaction.message_id, str(message.get("thread_ts") or ""), reaction.channel_id,
            is_dm=is_direct_channel(reaction.channel_id), dm_thread=self._dm_thread,
        )
        if command == self._dispatcher.stop_command:
            # The reaction says stop: no turn is started, the one running ends
            # — when it is the reactor's turn to end; anyone else is told so.
            stop = await self._dispatcher.stop_turn(self._agent, conversation_id, gateway=GATEWAY_SLACK, user_id=reaction.user_id)
            if stop is TurnStop.NOT_THEIRS and isinstance(self._chat, WhisperedNotices):
                where = ConversationRef(channel_id=reaction.channel_id, conversation_id=conversation_id, message_id=reaction.message_id, thread_root_id=thread_root)
                await self._chat.whisper_notice(where, reaction.user_id, TURN_STOP_ANSWERS[stop])
            return
        quoted = None
        # All the message says — a bot's blocks and attachments too.
        text = message_text(message)
        if text:
            quoted = quoted_message(
                await self._author(message), text, self._reaction_commands.quote_limit
            )
        self._dispatcher.invoke_command(
            self._agent,
            gateway=GATEWAY_SLACK,
            channel_id=reaction.channel_id,
            conversation_id=conversation_id,
            kind=kind,
            text=f"/{command}",
            user_id=reaction.user_id,
            username=reactor.username if reactor is not None else "",
            quoted=quoted,
            thread_root_id=thread_root,
        )
        logger.info(
            "reaction :%s: by %s in %s runs /%s for %s",
            reaction.emoji, reaction.user_id, conversation_id, command, self._agent,
        )

    async def _author(self, message: dict[str, Any]) -> str:
        """Who wrote the reacted message, by username when Slack will say, else
        by the id the message carries — never nobody, since the quote is
        presented as this person's words."""
        user_id = str(message.get("user") or message.get("bot_id") or "")
        profile = await self._chat.get_user_profile(user_id) if user_id else None
        return (profile.username if profile is not None else "") or user_id

    async def _message(self, reaction: Reaction) -> dict[str, Any]:
        """The message the reaction was put on — its text, its author and, when
        it is a reply, its thread — or {} when Slack will not say: the command
        then runs without the quote, in the conversation the event alone names.
        Only the message with the reacted ``ts`` counts: an answer that is the
        thread without it is no quote at all, not the parent's words."""
        try:
            message = await fetch_message(self._app.client, reaction.channel_id, reaction.message_id)
        except SlackApiError as exc:
            error = str((exc.response or {}).get("error", "")) if exc.response else ""
            logger.warning(
                "could not read the message under a reaction in %s: %s%s",
                reaction.channel_id, error or exc,
                " — the app is most likely missing a *:history scope" if error == "missing_scope" else "",
            )
            return {}
        return message or {}
