# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Neutral chat vocabulary + ports. The ONLY shared language between gateways,
flows and stores — platform-specific fields never leak in here."""

from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.context import ContextSource, HistorySource
from crucible.ports.chat.flow import Flow, MessageSink
from crucible.ports.chat.gateway import AgentIdentity, Gateway
from crucible.ports.chat.interactions import InteractionService
from crucible.ports.chat.types import (
    KIND_CHANNEL,
    KIND_DM,
    KIND_THREAD,
    Action,
    Attachment,
    ConversationRef,
    IncomingMessage,
    OutgoingFile,
    UserProfile,
)

__all__ = [
    "ChatClient",
    "ContextSource",
    "HistorySource",
    "Flow",
    "MessageSink",
    "Gateway",
    "AgentIdentity",
    "Action",
    "Attachment",
    "InteractionService",
    "ConversationRef",
    "IncomingMessage",
    "OutgoingFile",
    "UserProfile",
    "KIND_THREAD",
    "KIND_DM",
    "KIND_CHANNEL",
]
