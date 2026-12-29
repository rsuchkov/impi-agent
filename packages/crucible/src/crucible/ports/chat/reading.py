# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tool-facing port for reading one message of the conversation a turn runs in.

The sibling of ``FileService``: a tool names a message by its id, the service
resolves ``runtime_session_id`` to the conversation and asks the agent's own
chat client for that message there (``ChatClient.get_post``) — so a message
of another conversation is not found, however its id was learned. The
history a turn is given cuts a long message short and names this tool as the
way to the rest; the name lives here so the two cannot drift apart.
"""

from typing import Protocol

from crucible.ports.chat.types import PostSnippet

READ_MESSAGE_TOOL = "read_message"


class MessageUnreadable(Exception):
    """Reading failed for a reason the agent should hear: no conversation to
    read in, or a platform that would not answer."""


class MessageReader(Protocol):
    async def read(self, agent: str, runtime_session_id: str, message_id: str) -> PostSnippet | None:
        """The message ``message_id`` of the conversation the session runs in,
        whole; None when that conversation has no such message. Raises
        MessageUnreadable when it cannot be asked."""
        ...
