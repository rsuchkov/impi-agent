# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Whether a turn may run at all, as distinct from what it may do.

``ports.entitlement`` says what a conversation is allowed out of its agent's
profile; this port says whether the person who wrote may have a turn right
now. An application that knows better than the chat platform who is on the
other side — a chat session lives for months while the systems the agent acts
in expect a person to sign in again every few hours — answers from the message
that opens the turn: admitted, or not, with a word for the person and a link
only they may follow (a sign-in). The flow then runs no turn: nothing is
rendered, no process starts, and the person is told privately
(``ports.chat.client.WhisperedNotices``); the turn's outcome is
``TurnOutcome.NOT_ADMITTED`` and its notice code ``NOTICE_NOT_ADMITTED``.

Asked once per author of the turn's messages, every turn, synthetic messages
included — a command, a click, a scheduled run — so the application's rule
decides what a turn with no person behind it gets. Without a source every
turn is admitted, which is how the engine has always behaved.

A click is asked about too, before it does anything — one that answers a
request for authorization or a question the turn waits on, a widget's, a
form's, a screen's: through the same ``admit``, with the message
``click_message`` makes of it (who clicked, where, ``synthetic``, and the
click's kind and control in the scope's attributes, so a rule can make
exceptions by either). A click that is not admitted resolves nothing and
consumes nothing — the card stays live for after the sign-in — and the
person is told privately as for a message (``ClickNotAdmitted``).
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from crucible.ports.chat.types import (
    KIND_CHANNEL,
    KIND_THREAD,
    Click,
    ConversationRef,
    IncomingMessage,
)
from crucible.ports.turn import TurnScope

NOTICE_NOT_ADMITTED = "not_admitted"

# The attribute on the scope of a click's message (``click_message``) that
# says which kind of click it is: one of the ``CLICK_*`` words below.
CLICK_KIND_ATTRIBUTE = "click_kind"
# The attribute on the same scope that names the control clicked — its
# ``Action.id``, "" where the platform did not say — so a rule can let one
# control through (a "deny" that needs no sign-in, say).
CLICK_ACTION_ATTRIBUTE = "click_action_id"

# The kinds of click (``CLICK_KIND_ATTRIBUTE``):
CLICK_APPROVAL = "approval"  # answers a request for authorization: a gated tool call, a credential
CLICK_PENDING = "pending"  # answers a question the turn waits on (a confirm, a choice)
CLICK_WIDGET = "widget"  # a widget's, fed back to the agent as a new turn
CLICK_FORM = "form"  # opens a form or submits it
CLICK_SCREEN = "screen"  # opens or drives a screen the engine draws itself


@dataclass(frozen=True)
class NotAdmitted:
    """Why a person may not have a turn now, said to them alone. ``text`` is a
    sentence for them; ``link`` where they go to be admitted (a sign-in URL,
    theirs alone — never posted where others read), ``label`` the word on its
    button where the platform has one ("" = the client's default)."""

    text: str
    link: str = ""
    label: str = ""
    # The notice code the person's client gets; the application's rule says
    # ``not_admitted`` and the engine's budget rule its own word.
    code: str = NOTICE_NOT_ADMITTED


class TurnAdmission(Protocol):
    """Where a flow asks whether a turn may run: answered from the message
    that opens it (who sent it, where), before anything else happens."""

    async def admit(self, agent: str, msg: IncomingMessage) -> NotAdmitted | None:
        """None = admitted; ``NotAdmitted`` = not, and what to tell the person."""
        ...


@dataclass(frozen=True)
class ClickOrigin:
    """Who clicked and where, as the gateway the click came through knows it:
    the person (``user_id``, ``username`` when the payload names it), the
    gateway, the channel and thread the card is in ("" where the payload does
    not say), and the control (``action_id``)."""

    user_id: str = ""
    gateway: str = ""
    username: str = ""
    channel_id: str = ""
    thread_root_id: str = ""
    action_id: str = ""


class ClickNotAdmitted(Exception):
    """A click the admission did not admit: nothing was resolved, consumed or
    drawn, and the card stays live. The gateway the click came through tells
    the clicker ``verdict`` privately — with its link — or answers in its own
    refusal shape. ``agent`` and ``ref`` say whose card it was and where, when
    the engine knows (a widget, a form): where a click's own payload names no
    place to tell the person (a form's submission), that is the place."""

    def __init__(self, verdict: NotAdmitted, *, agent: str = "", ref: ConversationRef | None = None) -> None:
        super().__init__(verdict.text)
        self.verdict = verdict
        self.agent = agent
        self.ref = ref


def click_message(
    kind: str,
    origin: ClickOrigin,
    *,
    text: str = "",
    ref: ConversationRef | None = None,
    conversation_kind: str = "",
    data: str = "",
    interaction_id: str = "",
) -> IncomingMessage:
    """The message a click is asked about: the clicker's, marked ``synthetic``
    — not typed by a human, like every message the engine makes of a click —
    with ``kind`` (``CLICK_*``) and the control under the scope's attributes
    and in its ``click``. ``text`` is what the click says (the control's
    value, the command typed); ``ref`` and ``conversation_kind`` the
    conversation when the engine knows it, else the channel and thread the
    gateway saw. It opens no turn: the scope's turn id is empty."""
    where = ref or ConversationRef(
        channel_id=origin.channel_id,
        conversation_id=origin.thread_root_id or origin.channel_id,
        message_id="",
        thread_root_id=origin.thread_root_id,
    )
    return IncomingMessage(
        ref=ConversationRef(
            channel_id=where.channel_id,
            conversation_id=where.conversation_id,
            message_id=f"click-{uuid4().hex[:12]}",
            thread_root_id=where.thread_root_id,
        ),
        text=text,
        user_id=origin.user_id,
        username=origin.username,
        kind=conversation_kind or (KIND_THREAD if where.thread_root_id else KIND_CHANNEL),
        synthetic=True,
        gateway=origin.gateway,
        click=Click(action_id=origin.action_id, data=data, interaction_id=interaction_id),
        turn=TurnScope(
            turn_id="",
            attributes={CLICK_KIND_ATTRIBUTE: kind, CLICK_ACTION_ATTRIBUTE: origin.action_id},
        ),
    )
