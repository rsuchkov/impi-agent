# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ChatMessageReader: the concrete MessageReader — resolve the conversation,
ask the agent's own chat client for one message in it.

It shares the resolution the file service does (session record -> the
conversation's address on the gateway it last spoke through, presence -> the
agent's own client), which is why it lives beside it. The address is the
conversation's, not the place a turn answers in: a direct message answered in
a thread is still the whole direct message.
"""

import logging

from crucible.interactions.presence import AgentPresence
from crucible.interactions.service import conversation_ref
from crucible.ports.chat.reading import MessageUnreadable
from crucible.ports.chat.types import PostSnippet
from crucible.store.base import SessionStore

logger = logging.getLogger(__name__)


class ChatMessageReader:
    def __init__(self, presence: AgentPresence, sessions: SessionStore) -> None:
        self._presence = presence
        self._sessions = sessions

    async def read(self, agent: str, runtime_session_id: str, message_id: str) -> PostSnippet | None:
        record = await self._sessions.get_by_runtime_session(runtime_session_id)
        chat = self._presence.poster(agent, record.last_gateway) if record else None
        if record is None or chat is None:
            logger.warning("read message: no session/client for %s / %s", agent, runtime_session_id)
            raise MessageUnreadable("this conversation could not be resolved, so no message could be read")
        try:
            return await chat.get_post(conversation_ref(record, record.last_gateway), message_id)
        except Exception as exc:
            logger.warning("read message %s for %s failed", message_id, agent, exc_info=True)
            raise MessageUnreadable(f"the chat platform would not give message {message_id}: {exc}") from exc
