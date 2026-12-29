# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""MattermostReactions: an emoji on a post as a command, over the WebSocket.

The Mattermost half of what ``gateways/reactions.py`` describes: a
``reaction_added`` frame whose emoji the agent's map names runs the mapped
command in the conversation of the post under it, through the same
``invoke_command`` a slash command uses. The frame names the post by id only,
so the post is read back first — for its text, its author, its thread and, when
it has no thread, whether its channel is a direct message.
"""

import logging
from collections.abc import Callable

from mattermostautodriver import AsyncTypedDriver

from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.mattermost.events import (
    DIRECT_CHANNEL_TYPE,
    conversation_of,
    post_text,
)
from crucible.gateways.reactions import (
    Reaction,
    ReactionCommands,
    quoted_message,
    reacted_by_an_agent,
)
from crucible.interactions.results import TURN_STOP_ANSWERS
from crucible.ports.chat.client import ChatClient, WhisperedNotices
from crucible.ports.chat.directory import AgentDirectory
from crucible.ports.chat.flow import TurnStop
from crucible.ports.chat.gateway import GATEWAY_MATTERMOST
from crucible.ports.chat.types import ConversationRef

logger = logging.getLogger(__name__)


class MattermostReactions:
    """The reactions of one Mattermost bot that are commands."""

    def __init__(
        self,
        driver: AsyncTypedDriver,
        dispatcher: GatewayDispatcher,
        chat: ChatClient,
        *,
        agent: str,
        reaction_commands: ReactionCommands,
        own_user_id: Callable[[], str],
        directory: AgentDirectory | None = None,
        dm_thread: bool = False,
    ) -> None:
        self._driver = driver
        self._dispatcher = dispatcher
        self._chat = chat
        self._agent = agent
        self._reaction_commands = reaction_commands
        self._dm_thread = dm_thread
        # Learned at login, after this is built — so asked for, not copied.
        self._own_user_id = own_user_id
        self._directory = directory
        # A channel's type never changes, and a reaction storm must not become
        # a lookup storm.
        self._channel_types: dict[str, str] = {}

    async def handle_reaction(self, reaction: Reaction) -> None:
        command = self._reaction_commands.by_emoji.get(reaction.emoji)
        if command is None:
            return
        reactor = await self._chat.get_user_profile(reaction.user_id)
        if reacted_by_an_agent(reaction.user_id, self._own_user_id(), self._directory, reactor):
            return
        try:
            post = await self._driver.posts.get_post(reaction.message_id)
        except Exception:
            logger.warning("could not read post %s under a reaction", reaction.message_id, exc_info=True)
            return
        if not isinstance(post, dict):
            return
        channel_id = str(post.get("channel_id") or reaction.channel_id)
        root_id = str(post.get("root_id") or "")
        # A reply's conversation is its thread whatever the channel; whether
        # the channel is a direct one still says who reads the thread.
        is_dm = await self._channel_type(channel_id) == DIRECT_CHANNEL_TYPE
        conversation_id, kind, thread_root = conversation_of(reaction.message_id, root_id, channel_id, is_dm=is_dm, dm_thread=self._dm_thread)
        if command == self._dispatcher.stop_command:
            # The reaction says stop: no turn is started, the one running ends
            # — when it is the reactor's turn to end; anyone else is told so.
            stop = await self._dispatcher.stop_turn(self._agent, conversation_id, gateway=GATEWAY_MATTERMOST, user_id=reaction.user_id)
            if stop is TurnStop.NOT_THEIRS and isinstance(self._chat, WhisperedNotices):
                where = ConversationRef(channel_id=channel_id, conversation_id=conversation_id, message_id=reaction.message_id, thread_root_id=thread_root)
                await self._chat.whisper_notice(where, reaction.user_id, TURN_STOP_ANSWERS[stop])
            return
        quoted = None
        # All the post says — an integration's attachments too.
        text = post_text(post)
        if text:
            quoted = quoted_message(
                await self._author(str(post.get("user_id") or "")), text,
                self._reaction_commands.quote_limit,
            )
        self._dispatcher.invoke_command(
            self._agent,
            gateway=GATEWAY_MATTERMOST,
            channel_id=channel_id,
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

    async def _author(self, user_id: str) -> str:
        """Who wrote the reacted post, by username when Mattermost will say,
        else by id — never nobody, since the quote is presented as this
        person's words."""
        profile = await self._chat.get_user_profile(user_id) if user_id else None
        return (profile.username if profile is not None else "") or user_id

    async def _channel_type(self, channel_id: str) -> str:
        known = self._channel_types.get(channel_id)
        if known is not None:
            return known
        try:
            channel = await self._driver.channels.get_channel(channel_id)
            kind = str(channel.get("type") or "") if isinstance(channel, dict) else ""
        except Exception:
            logger.warning("get_channel %s failed", channel_id, exc_info=True)
            kind = ""
        if kind:
            self._channel_types[channel_id] = kind
        return kind
