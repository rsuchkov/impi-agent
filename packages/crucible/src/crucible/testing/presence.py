# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Build an AgentPresence for tests from a chat client (and an optional sink)."""

from crucible.interactions import AgentSink, MappingPresence
from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.flow import MessageSink
from crucible.ports.chat.types import IncomingMessage


class _DropSink:
    """A MessageSink that drops messages — for poster-only tests that never route."""

    def submit(self, msg: IncomingMessage, chat: ChatClient) -> None:
        pass


def presence_of(
    chat: ChatClient, *, sink: MessageSink | None = None, agent: str = "assistant",
    gateways: dict[str, ChatClient] | None = None, default: str = "mattermost",
) -> MappingPresence:
    """A single-agent presence: `poster(agent)` -> chat, `sink(agent)` -> the sink.
    ``gateways`` adds more chat clients by gateway name beside the default."""
    clients = {default: chat, **(gateways or {})}
    return MappingPresence({agent: AgentSink(sink=sink or _DropSink(), gateways=clients, default=default)})
