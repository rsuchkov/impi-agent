# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Answering a card's control for a gateway with no platform behind it.

A program reads a card from a journal and answers one of its controls by id;
the http and ws gateways take the answer the same way. What the control is
decides where it goes: a confirmation's goes to the approvals (a verdict), a
screen's redraws the screen, a question the turn is blocked on is resolved.
Forms are not opened on such a gateway. The admission is asked on the way
(``origin``): a click it does not admit raises ``ClickNotAdmitted`` here as
everywhere, nothing answered and the card still live.

What the gateway does with the card afterwards — retire it in the journal,
tell the caller — is said in the result, in the gateway's own terms.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from crucible.approvals import APPROVAL_KEY, ApprovalOutcome
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.interactions.screens import SCREEN_KEY, STATE_KEY
from crucible.ports.admission import ClickOrigin
from crucible.ports.chat.types import ACTION_BUTTON, Action

# Why a control's answer was refused: what the program acts on.
REFUSED_NOT_FOUND = "not_found"  # nothing waits for this answer any more
REFUSED_NOT_AVAILABLE = "not_available"  # a control this gateway — or an engine with interactivity off — cannot answer
REFUSED_VALIDATION = "validation"  # the answer is not one the control offers, or a field of the request is not what it must be

# What a card says once its controls are gone.
NO_LONGER_ACTIVE = "These controls are no longer active."


class ControlRefused(Exception):
    """The control's answer was not taken: ``code`` (``REFUSED_*``) and a
    sentence; ``retire`` is the text to retire the card with when it is dead
    (None: it stays as it is)."""

    def __init__(self, code: str, message: str, *, retire: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retire = retire


@dataclass(frozen=True)
class ControlAnswered:
    """The answer was taken: the ``outcome`` word the program is told, the
    text to retire the card with (None: the card stays — a verdict rewrites it
    itself), and what the clicker alone is told."""

    outcome: str
    retire: str | None = None
    private_note: str = ""


def control_value(action: Action, given: str) -> str:
    """The value the control answers with: a button's own, or one of a menu's
    options — what the card showed is what is answered, never the caller's
    word for it. Raises ``ControlRefused`` for a value the control does not offer."""
    if action.kind == ACTION_BUTTON:
        return action.value
    if action.options and given not in {c.value for c in action.options}:
        raise ControlRefused(REFUSED_VALIDATION, "`value` is not one of the control's options")
    return given


async def answer_control(
    dispatcher: GatewayDispatcher, action: Action, value: str, *,
    post_id: str, user_id: str, gateway: str, origin: ClickOrigin,
    answers: Mapping[str, object] | None = None,
) -> ControlAnswered:
    """Answer ``action`` of the card ``post_id`` with ``value`` for ``user_id``
    on ``gateway``; ``answers``, answers to a confirmation card's fields given
    with it. Raises ``ControlRefused`` and ``ClickNotAdmitted``."""
    context: Mapping[str, Any] = action.context
    if answers is not None and not context.get(APPROVAL_KEY):
        raise ControlRefused(REFUSED_VALIDATION, "`answers` answer a confirmation card's fields; this control has none")
    if context.get(APPROVAL_KEY):
        outcome = await dispatcher.resolve_approval(
            str(context[APPROVAL_KEY]), value, user_id, gateway=gateway, origin=origin, answers=answers,
        )
        if outcome is ApprovalOutcome.INVALID:
            raise ControlRefused(REFUSED_VALIDATION, "`answers` are not answers the card's fields take")
        return ControlAnswered(
            outcome.name.lower(), retire=NO_LONGER_ACTIVE if outcome is ApprovalOutcome.NOT_MINE else None,
        )
    if context.get(SCREEN_KEY):
        redrawn = await dispatcher.redraw_screen(
            str(context.get(STATE_KEY, "")), value, post_id=post_id, user_id=user_id, origin=origin,
        )
        # The caller is the clicker: what they alone are told is theirs to show.
        return ControlAnswered("redrawn", private_note=redrawn.private_note if redrawn is not None else "")
    if context.get("form"):
        raise ControlRefused(REFUSED_NOT_AVAILABLE, "forms cannot be opened on this gateway")
    # What remains is a request the turn is blocked on — a confirmation, a
    # question the runtime asked. Widgets the agent fires and forgets are not
    # advertised on such a gateway, so a token nobody waits on is a card that
    # has already been answered or withdrawn.
    token = str(context.get("token", ""))
    if not await dispatcher.resolve_pending(token, value, origin=origin):
        raise ControlRefused(REFUSED_NOT_FOUND, "nothing is waiting for this answer any more", retire=NO_LONGER_ACTIVE)
    return ControlAnswered("resolved", retire=f"You chose: {action.label or value}" if value else "Answered.")
