# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The answers a person gives to the fields an application put on a confirmation
card (``ports.card_inputs``), as the engine checks and shows them: what a form
may ask with, where each field starts, whether an answer is one its field
takes, and how it reads to a person. "Answers" here are what was chosen in the
fields; the person's yes or no is the card's verdict (``Approval``).
"""

from collections.abc import Mapping

from crucible.ports.card_inputs import CARD_INPUT_TYPES
from crucible.ports.chat.types import Form, FormField

# How long a typed answer may be.
CARD_ANSWER_MAX = 500
# How long the label of the button opening the fields may be: the longest a
# chat draws whole (Slack's cap on a button's text).
CARD_OPEN_LABEL_MAX = 75


class CardAnswerError(ValueError):
    """An answer that is not one the field takes."""


def check_card_form(form: Form) -> None:
    """ValueError for a form a card cannot ask with: a type it does not take,
    a field without a name, two fields of one name, a pick with no options,
    or fields that do not start at answers they take (a required text left
    empty, a select starting at no option of its own) - Allow on such a card
    could never be taken; and a label for the button opening the fields
    (``open_label``) longer than a chat draws whole."""
    if len(form.open_label) > CARD_OPEN_LABEL_MAX:
        raise ValueError(f"the card's open_label must be at most {CARD_OPEN_LABEL_MAX} characters "
                         f"(got {len(form.open_label)})")
    names: set[str] = set()
    for field in form.fields:
        if field.type not in CARD_INPUT_TYPES:
            raise ValueError(f"card field {field.name!r}: type {field.type!r} is not one a card asks with "
                             f"({', '.join(sorted(CARD_INPUT_TYPES))})")
        if not field.name or field.name in names:
            raise ValueError(f"card field {field.name!r}: each field needs a name of its own")
        if field.type in ("select", "radio") and not field.option_choices():
            raise ValueError(f"card field {field.name!r}: a {field.type} needs options")
        names.add(field.name)
    try:
        checked_answers(form, initial_answers(form), start={})
    except CardAnswerError as exc:
        raise ValueError(f"the card's fields do not start at answers they take: {exc}") from exc


def initial_answers(form: Form) -> dict[str, str]:
    """What each field starts at: its ``value``; a pick without one starts at
    its first option, a bool at false."""
    answers: dict[str, str] = {}
    for field in form.fields:
        if field.value:
            answers[field.name] = field.value
        elif field.type in ("select", "radio"):
            answers[field.name] = field.option_choices()[0].value
        elif field.type == "bool":
            answers[field.name] = "false"
        else:
            answers[field.name] = ""
    return answers


def checked_answers(form: Form, answers: Mapping[str, object], *, start: Mapping[str, str] | None = None) -> dict[str, str]:
    """``answers`` over ``start`` (the field's initial answers when None),
    each checked against its field; ``CardAnswerError`` for a name the form
    has no field for or a value the field does not take."""
    fields = {field.name: field for field in form.fields}
    result = dict(start if start is not None else initial_answers(form))
    for name, raw in answers.items():
        field = fields.get(name)
        if field is None:
            raise CardAnswerError(f"{name!r} is not a field of this card")
        result[name] = _checked(field, raw)
    return result


def _checked(field: FormField, raw: object) -> str:
    value = "" if raw is None else str(raw) if not isinstance(raw, bool) else ("true" if raw else "false")
    if field.type in ("select", "radio"):
        if value not in {choice.value for choice in field.option_choices()}:
            raise CardAnswerError(f"{field.name}: {value[:80]!r} is not one of its options")
        return value
    if field.type == "bool":
        # A platform's checkbox says yes or no, or nothing when unticked.
        word = value.strip().lower()
        if word not in ("true", "false", "yes", "no", ""):
            raise CardAnswerError(f"{field.name}: a yes or no is true or false")
        return "true" if word in ("true", "yes") else "false"
    if len(value) > CARD_ANSWER_MAX:
        raise CardAnswerError(f"{field.name}: at most {CARD_ANSWER_MAX} characters")
    if not value and not field.optional:
        raise CardAnswerError(f"{field.name}: an answer is needed")
    if field.type == "number" and value:
        try:
            float(value)
        except ValueError:
            raise CardAnswerError(f"{field.name}: {value[:40]!r} is not a number") from None
    return value


def answer_label(field: FormField, value: str) -> str:
    """How an answer reads to a person: a pick's label (with its group), a
    bool as yes or no, text as it is."""
    if field.type in ("select", "radio"):
        for choice in field.option_choices():
            if choice.value == value:
                return f"{choice.label} ({choice.group})" if choice.group else choice.label
    if field.type == "bool":
        return "yes" if value == "true" else "no"
    return value
