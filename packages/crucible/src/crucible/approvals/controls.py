# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The three answers a human can give, as controls on a card.

Allow once, allow for a while, deny. The ladder of windows is filtered by
whoever is asking — a policy's ceiling, a deployment's ceiling — so a card never
offers a duration that would be refused when clicked.
"""

from collections.abc import Iterable

from crucible.approvals.card_answers import answer_label
from crucible.approvals.pending import (
    ANSWER_DENY,
    ANSWER_GRANT_PREFIX,
    ANSWER_ONCE,
    APPROVAL_KEY,
    Approval,
)
from crucible.ports.chat.types import (
    ACTION_SELECT,
    CHANGE_INPUTS_LABEL,
    CHANGE_INPUTS_VALUE,
    VERDICT_ALLOWED_FOR,
    VERDICT_ALLOWED_ONCE,
    VERDICT_DENIED,
    Action,
    ApprovalCard,
    Choice,
    Form,
)

# An hour is the coarsest useful answer and a minute the finest: below that the
# window closes before the thing it was opened for finishes, and above it the
# window outlives the reason anyone remembers giving it.
GRANT_LADDER = (60, 300, 900, 3600)

_ALLOW_ONCE_LABEL = "Allow once"
_DENY_LABEL = "Deny"
_GRANT_PLACEHOLDER = "Allow for…"


def windows(ladder: tuple[int, ...] = GRANT_LADDER, *, ceiling_s: int = 0) -> tuple[int, ...]:
    """The window lengths worth offering, longest last. Empty when no window is
    allowed at all, which is how a card ends up with no dropdown rather than a
    dropdown whose every choice would be capped to nothing."""
    if ceiling_s <= 0:
        return ()
    return tuple(seconds for seconds in ladder if seconds <= ceiling_s)


def humanize(seconds: int) -> str:
    """A duration as a human would say it — the dropdown's labels, and the line
    the log shows an operator afterwards."""
    if seconds % 3600 == 0 and seconds >= 3600:
        hours = seconds // 3600
        return f"{hours} hour" if hours == 1 else f"{hours} hours"
    if seconds % 60 == 0 and seconds >= 60:
        return f"{seconds // 60} min"
    return f"{seconds}s"


def approval_actions(token: str, *, offers: tuple[int, ...] = ()) -> list[Action]:
    """Allow once, optionally allow for a while, deny."""
    context = {APPROVAL_KEY: token}
    actions = [
        Action(
            id="once", label=_ALLOW_ONCE_LABEL, value=ANSWER_ONCE,
            style="primary", context=context,
        )
    ]
    if offers:
        actions.append(
            Action(
                id="grant", label=_GRANT_PLACEHOLDER, kind=ACTION_SELECT,
                options=tuple(
                    Choice(label=humanize(seconds), value=f"{ANSWER_GRANT_PREFIX}{seconds}")
                    for seconds in offers
                ),
                context=context,
            )
        )
    actions.append(
        Action(id="deny", label=_DENY_LABEL, value=ANSWER_DENY, style="danger", context=context)
    )
    return actions


def change_inputs_action(card: ApprovalCard, actions: list[Action]) -> Action | None:
    """The button that opens a confirmation's fields, while the card has
    fields and still waits for its verdict (``actions`` are its Allow and Deny
    buttons; their token rides on this one too): labelled as the application's
    form says (``Form.open_label``), else "Change…". A chat draws it beside the answers
    chosen now, apart from Allow and Deny, and opens the fields as a form; a
    program answers them with the click instead."""
    token = next((a.context.get(APPROVAL_KEY) for a in actions if a.context.get(APPROVAL_KEY)), "")
    if card.inputs is None or not card.inputs.fields or card.verdict or not token:
        return None
    return Action(
        id=CHANGE_INPUTS_VALUE,
        label=card.inputs.open_label.strip() or CHANGE_INPUTS_LABEL,
        value=CHANGE_INPUTS_VALUE,
        context={APPROVAL_KEY: token},
    )


def answers_said(form: Form, changed: Iterable[str]) -> str:
    """What a person who changed a card's fields is told, where the card
    cannot show it: what the ``changed`` fields hold now (``form`` as the card
    holds it — the answers checked, a ticked box as a yes), and what to do next."""
    names = set(changed)
    chosen = ", ".join(
        f"{field.label or field.name}: {answer_label(field, field.value)}"
        for field in form.fields if field.name in names
    )
    return f"Chosen — {chosen}. Press Allow on the card to run with it."


def verdict_of(answer: Approval) -> tuple[str, str]:
    """How an answered card closes: its verdict (``ApprovalCard.verdict``)
    and the words its headline says it in. A window's length is
    ``answer.grant_s``."""
    if not answer.allowed:
        return VERDICT_DENIED, "Denied"
    if answer.grant_s > 0:
        return VERDICT_ALLOWED_FOR, f"Allowed for {humanize(answer.grant_s)}"
    return VERDICT_ALLOWED_ONCE, "Allowed once"
