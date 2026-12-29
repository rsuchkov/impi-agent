# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A form the adapter asks the person to fill, as the questions the engine puts
in a conversation.

ACP's form elicitation carries a flat JSON Schema: string fields picked from a
list (``oneOf`` titled values, or a plain ``enum``), lists picked from one
(``items`` with ``anyOf`` or ``enum``), yes/no fields (``boolean``), and fields
typed in. The engine asks a person through ``UiBridge`` — a pick from a list,
or yes/no — so a field of the first three kinds is one question, a field typed
in is left empty where the form allows it, and a form that needs one typed in
cannot be asked at all. A list is answered with the one pick a card takes.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from acp.schema import ElicitationSchema

from crucible.ports.agent.ui import UiOutcome, UiRequest

_SELECT = "select"
_CONFIRM = "confirm"

# What an answered field holds, as the form's content takes it.
AnswerValue = str | bool | list[str]


@dataclass(frozen=True)
class FormQuestion:
    """One field of a form, asked as one question: its key in the answer, the
    words it is asked in, and — for a pick — the titles shown with the value
    each answers."""

    key: str
    prompt: str
    method: str
    choices: tuple[tuple[str, str], ...] = ()
    as_list: bool = False

    def request(self, request_id: str) -> UiRequest:
        if self.method == _CONFIRM:
            return UiRequest(request_id=request_id, method=_CONFIRM, message=self.prompt)
        return UiRequest(
            request_id=request_id, method=_SELECT, title=self.prompt,
            options=tuple(title for title, _ in self.choices),
        )

    def answer(self, outcome: UiOutcome) -> AnswerValue | None:
        """The field's value from the person's answer; None when they gave none
        or picked what the field does not offer."""
        if outcome.cancelled:
            return None
        if self.method == _CONFIRM:
            return outcome.confirmed
        value = next((value for title, value in self.choices if title == outcome.value), None)
        if value is None:
            return None
        return [value] if self.as_list else value


def form_questions(message: str, requested: ElicitationSchema) -> list[FormQuestion] | None:
    """The questions the form comes to, in its order; None when it needs an
    answer no question can give (a required field typed in) or asks nothing.
    A lone question is asked in the form's own words; one of several, in its
    field's."""
    schema = requested.model_dump(by_alias=True, exclude_none=True)
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return None
    required = set(schema.get("required") or ())
    questions: list[FormQuestion] = []
    for key, prop in properties.items():
        question = _question(str(key), prop) if isinstance(prop, Mapping) else None
        if question is None:
            if key in required:
                return None
            continue
        questions.append(question)
    if not questions:
        return None
    if len(questions) == 1:
        lone = questions[0]
        return [FormQuestion(lone.key, message or lone.prompt, lone.method, lone.choices, lone.as_list)]
    return [
        question if question.prompt else FormQuestion(question.key, message, question.method, question.choices, question.as_list)
        for question in questions
    ]


def _question(key: str, prop: Mapping[str, Any]) -> FormQuestion | None:
    prompt = str(prop.get("description") or prop.get("title") or "")
    kind = prop.get("type")
    if kind == "boolean":
        return FormQuestion(key, prompt, _CONFIRM)
    if kind == "string":
        choices = _choices(prop.get("oneOf"), prop.get("enum"))
        return FormQuestion(key, prompt, _SELECT, choices) if choices else None
    if kind == "array":
        items = prop.get("items")
        if not isinstance(items, Mapping):
            return None
        choices = _choices(items.get("anyOf"), items.get("enum"))
        return FormQuestion(key, prompt, _SELECT, choices, as_list=True) if choices else None
    return None


def _choices(titled: Any, plain: Any) -> tuple[tuple[str, str], ...]:
    if isinstance(titled, Sequence) and not isinstance(titled, str):
        return tuple(
            (str(option.get("title") or option["const"]), str(option["const"]))
            for option in titled
            if isinstance(option, Mapping) and option.get("const") is not None
        )
    if isinstance(plain, Sequence) and not isinstance(plain, str):
        return tuple((str(value), str(value)) for value in plain)
    return ()
