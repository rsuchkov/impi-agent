"""Mattermost adapter — the ONLY layer that knows the Mattermost API.

events.py    — pure WS-frame normalization into neutral chat types, and
               what a post says (post_text: its message and attachments)
options.py   — MATTERMOST_URL -> driver options dict
client.py    — ChatClient implementation (posts, reactions, chunking)
gateway.py   — WS loop + respond decision, dispatches into a Flow
callbacks.py — MM interactive-callback wire-shape <-> neutral callbacks
reactions.py — an emoji on a post as a command, over the same WS loop
"""

from crucible.gateways.mattermost.callbacks import MattermostCallbackCodec
from crucible.gateways.mattermost.client import MattermostChatClient
from crucible.gateways.mattermost.events import post_text
from crucible.gateways.mattermost.gateway import MattermostGateway
from crucible.gateways.mattermost.options import driver_options

__all__ = [
    "MattermostCallbackCodec",
    "MattermostChatClient",
    "MattermostGateway",
    "driver_options",
    "post_text",
]
