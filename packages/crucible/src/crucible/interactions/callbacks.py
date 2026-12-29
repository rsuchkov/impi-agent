# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Neutral interaction-callback vocabulary.

A gateway delivers widget clicks and modal submissions in its own wire shape
(Mattermost over an HTTP callback, Slack over the socket). A ``CallbackCodec``
translates that shape to and from these neutral records, so the HTTP receiver and
the InteractionDispatcher never speak a platform's payload/response format.
"""

import json
from dataclasses import dataclass, field
from typing import Protocol

from crucible.ports.chat.types import CARD_INPUTS_STATE_PREFIX


@dataclass(frozen=True)
class ActionCallback:
    """A normalized button/select click."""

    token: str = ""  # the widget / pending-UI token carried in the action's context
    value: str = ""  # the chosen value (button value or picked option)
    label: str = ""  # what the control said, for the message that says what was chosen
    action_id: str = ""  # the control's own id (``Action.id``), for the click facts
    data: str = ""  # the application's data on the control (``Action.data``)
    form_token: str = ""  # set when the click is a "fill in" button that opens a form
    trigger: str = ""  # short-lived token to open a modal (form-open clicks only)
    user_id: str = ""  # who clicked
    username: str = ""  # their login name, where the payload says it
    channel_id: str = ""  # the channel the card is in, where the payload says it
    # "user" / "channel" when the widget was a picker — then ``value`` is a
    # platform id the engine resolves to a name before the agent sees it.
    pick: str = ""
    # Set when the click belongs to a screen the engine renders itself: which
    # screen, its encoded state, and the message to rewrite in place.
    screen: str = ""
    state: str = ""
    post_id: str = ""
    # Set when the click answers a request for authorization — a credential an
    # agent asked for, a tool call the engine gated. Separate from ``token``,
    # which carries the runtime's own blocking confirm: that one is addressed to
    # the conversation and leaves nothing behind, while these are answered with
    # a duration and may open a window.
    approval: str = ""
    thread_root_id: str = ""  # the thread the card sits in, where its controls say it (``THREAD_KEY``)
    # Set when the card clicked was shown to the clicker alone and its platform
    # cannot rewrite it by its id (``WHISPERED_KEY`` in the action's context, put
    # there at post time): nothing retires the card, so the click's own reply
    # says what it decided.
    whispered: bool = False


# The context key a client marks a whispered card's actions with — Mattermost,
# whose click says nothing else about the post it came from.
WHISPERED_KEY = "whispered"
# The thread a card shown to one person sits in, on its controls: a platform
# whose click names no thread says it this way, for what the engine tells that
# person afterwards to land beside the card.
THREAD_KEY = "thread"


@dataclass(frozen=True)
class DialogCallback:
    """A normalized modal-form submission."""

    state: str = ""  # the form token echoed back from the open call
    submission: dict = field(default_factory=dict)  # field name -> value
    cancelled: bool = False  # the user dismissed the modal
    user_id: str = ""


@dataclass(frozen=True)
class CommandCallback:
    """A normalized slash-command invocation.

    ``root_id`` is the thread the command was typed in ("" outside a thread) —
    it becomes the conversation the agent's turn runs in. ``token`` is the
    platform's per-command verification token, checked against the configured
    ones before anything reaches an agent."""

    command: str = ""  # the trigger, e.g. "/summarize"
    text: str = ""  # arguments typed after the trigger
    channel_id: str = ""
    root_id: str = ""  # thread root, "" when invoked outside a thread
    user_id: str = ""  # who invoked it
    user_name: str = ""
    token: str = ""  # per-command verification token
    response_url: str = ""  # for delayed replies (unused today)
    # Typed in a direct message: the other person in it (the invoker themself
    # in a note to self); "" when it was not typed in one. The receiver counts
    # it as the agent's direct message only when that other person is the agent.
    direct_with: str = ""


class CallbackCodec(Protocol):
    """A gateway's translation between its callback wire-shape and the neutral
    callbacks/replies. Injected into the receiver so the receiver stays neutral.

    ``reply_*`` return the response body a platform expects for a callback:
    ``reply_replace`` swaps the widget message text and drops its buttons,
    ``reply_notice`` shows an ephemeral note, ``reply_none`` makes no change,
    ``reply_ack`` answers a command immediately (a receipt — the agent's own
    reply follows in the conversation when the turn finishes). A ``link`` on
    a notice or an ack is a URL for the clicker alone (a sign-in), shown as
    the platform shows one — ``label`` its word, the client's default when
    ""."""

    @property
    def gateway(self) -> str:
        """Which gateway's callbacks these are (``ports.chat.gateway.GATEWAY_*``):
        a click judged by who clicked needs to know where the id comes from."""
        ...

    def parse_action(self, body: dict) -> ActionCallback: ...
    def parse_dialog(self, body: dict) -> DialogCallback: ...
    def parse_command(self, body: dict) -> CommandCallback: ...
    def reply_replace(self, text: str) -> dict: ...
    def reply_notice(self, text: str, *, link: str = "", label: str = "") -> dict: ...
    def reply_none(self) -> dict: ...
    def reply_ack(self, text: str, *, link: str = "", label: str = "") -> dict: ...


@dataclass(frozen=True)
class CardFormState:
    """What a card's form travels with, out to the platform and back with its
    submission: the card's token, the agent whose client opened it, and —
    for telling the person what they chose where the card cannot be drawn
    again (one shown to them alone) — whether it was whispered and where.
    The token is what is checked: the rest only says where to speak."""

    token: str
    agent: str
    whispered: bool = False
    channel_id: str = ""
    thread_root_id: str = ""

    def encode(self) -> str:
        return CARD_INPUTS_STATE_PREFIX + json.dumps(
            {"t": self.token, "a": self.agent, "w": self.whispered, "c": self.channel_id, "r": self.thread_root_id},
            separators=(",", ":"),
        )

    @staticmethod
    def decode(state: str) -> "CardFormState | None":
        """The state of a card's form, or None for any other form's."""
        if not state.startswith(CARD_INPUTS_STATE_PREFIX):
            return None
        try:
            d = json.loads(state[len(CARD_INPUTS_STATE_PREFIX):])
            return CardFormState(
                token=str(d["t"]), agent=str(d.get("a", "")), whispered=bool(d.get("w")),
                channel_id=str(d.get("c", "")), thread_root_id=str(d.get("r", "")),
            )
        except (ValueError, KeyError, TypeError):
            return None
