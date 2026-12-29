# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Slack adapter — the only layer that knows the Slack API (slack_bolt/slack_sdk).

events.py    — pure event normalization into neutral chat types
message_text.py — a message's words: its text, blocks and legacy attachments
rendering.py — Block Kit rendering + the widget token round-trip
formatter.py — Markdown -> mrkdwn conversion for outgoing agent prose
client.py    — ChatClient + ChatAdmin over the AsyncWebClient
reactions.py — an emoji on a message as a command, over the same socket
interactions.py — clicks, modals, shortcuts and slash commands over the socket,
               routed to the neutral InteractionDispatcher (no HTTP receiver);
               usable without a gateway by an app that runs no agents
gateway.py   — Socket Mode loop + respond decision for messages; composes the
               interactions beside them
"""

from crucible.gateways.slack.client import SlackChatClient
from crucible.gateways.slack.gateway import SlackGateway
from crucible.gateways.slack.home import PublishHome, SlackHome
from crucible.gateways.slack.interactions import (
    DEFAULT_COMMAND_SHORTCUT_PREFIX,
    SlackInteractions,
)
from crucible.gateways.slack.message_text import message_text

# Appended to a Slack agent's system prompt. The gateway converts outgoing
# Markdown to Slack's blocks itself (reply.py): prose to mrkdwn, a Markdown
# table to a table block; the model only needs to write plain Markdown.
PROMPT_HINT = (
    "You are connected through Slack. Write plain standard Markdown — it is "
    "converted to Slack formatting automatically. Markdown tables are drawn "
    "as tables: keep one to at most 20 columns and 99 rows under the header. "
    "To show numbers as a chart, write a markvis 2 block: a fenced ```chart "
    "block with header lines `type: bar|line|area|pie`, `title: …` (at most "
    "50 characters), `x: <column>`, `y: <column>`, optionally `series: "
    "<column>` and `unit: …`, then a blank line, then the data as CSV with a "
    "header row — one row per x value (and per series value, long form). "
    "Slack draws these four types with at most 12 series (a pie: 12 "
    "segments), 20 x values and labels of at most 20 characters; anything "
    "else is shown as a table."
)

__all__ = [
    "DEFAULT_COMMAND_SHORTCUT_PREFIX",
    "PROMPT_HINT",
    "SlackChatClient",
    "SlackGateway",
    "PublishHome",
    "SlackHome",
    "SlackInteractions",
    "message_text",
]
