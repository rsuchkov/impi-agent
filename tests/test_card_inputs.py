"""The fields an application adds to a confirmation card (ports.card_inputs)
and the waiting card that holds the answers (approvals.pending)."""

import asyncio
from dataclasses import replace

import pytest

from crucible.approvals.card_answers import (
    CardAnswerError,
    answer_label,
    check_card_form,
    checked_answers,
    initial_answers,
)
from crucible.approvals.pending import (
    ANSWER_DENY,
    ANSWER_ONCE,
    ApprovalOutcome,
    PendingApprovals,
)
from crucible.ports.chat.types import CHANGE_INPUTS_VALUE, Choice, Form, FormField

PROFILE = FormField(
    name="profile", label="Access profile", type="select", value="ro",
    choices=(Choice("Read only", "ro", "Built-in"), Choice("Payments", "pay", "Custom")),
)
NOTE = FormField(name="note", label="Note", type="text", optional=True)
NOTIFY = FormField(name="notify", label="Notify", type="bool")
FORM = Form(title="Listener", fields=(PROFILE, NOTE, NOTIFY))


def test_a_card_asks_with_picks_yes_or_no_and_text_and_nothing_else() -> None:
    check_card_form(FORM)
    for bad in (
        Form(title="x", fields=(FormField(name="why", label="Why"),)),  # required, starts empty: Allow could never be taken
        Form(title="x", fields=(replace(PROFILE, value="admin"),)),  # starts at no option of its own
        Form(title="x", fields=(FormField(name="who", label="Who", type="user"),)),
        Form(title="x", fields=(FormField(name="p", label="P", type="select"),)),
        Form(title="x", fields=(PROFILE, PROFILE)),
        Form(title="x", fields=(FormField(name="", label="Nameless"),)),
    ):
        with pytest.raises(ValueError):
            check_card_form(bad)


def test_each_field_starts_where_the_application_put_it_or_at_its_first_option() -> None:
    assert initial_answers(FORM) == {"profile": "ro", "note": "", "notify": "false"}
    bare = Form(title="x", fields=(FormField(name="env", label="Env", type="radio", options=("stage", "prod")),))
    assert initial_answers(bare) == {"env": "stage"}


def test_an_answer_is_one_the_field_takes() -> None:
    assert checked_answers(FORM, {"profile": "pay", "notify": "yes"}) == {"profile": "pay", "note": "", "notify": "true"}
    assert checked_answers(FORM, {"notify": ""}, start={"profile": "pay", "note": "x", "notify": "true"})["notify"] == "false"
    for answers in ({"profile": "admin"}, {"other": "x"}, {"notify": "maybe"}, {"note": "x" * 501}):
        with pytest.raises(CardAnswerError):
            checked_answers(FORM, answers)
    required = Form(title="x", fields=(FormField(name="why", label="Why"),))
    with pytest.raises(CardAnswerError, match="an answer is needed"):
        checked_answers(required, {"why": ""})


def test_an_answer_reads_as_its_label_with_its_group() -> None:
    assert answer_label(PROFILE, "pay") == "Payments (Custom)"
    assert answer_label(NOTIFY, "true") == "yes"
    assert answer_label(NOTE, "hi") == "hi"


async def test_the_person_changes_the_answers_and_the_card_is_told_and_allow_carries_them() -> None:
    pending, told = PendingApprovals(), []
    future = pending.register(
        "tok", kind="tool", principal="assistant", scopes=("deploy",), approvers=frozenset({"u1"}),
        form=FORM, answers=initial_answers(FORM), on_answers=told.append,
    )
    assert pending.form_of("tok").fields[0].value == "ro"  # type: ignore[union-attr]
    assert pending.set_answers("tok", {"profile": "pay"}, "u2") is ApprovalOutcome.NOT_ALLOWED
    assert pending.set_answers("tok", {"profile": "admin"}, "u1") is ApprovalOutcome.INVALID
    assert pending.set_answers("tok", {"profile": "pay"}, "u1") is ApprovalOutcome.CHANGED
    assert told == [{"profile": "pay", "note": "", "notify": "false"}]
    assert pending.form_of("tok").fields[0].value == "pay"  # type: ignore[union-attr]
    assert pending.resolve("tok", ANSWER_ONCE, "u1") is ApprovalOutcome.RESOLVED
    answer = await asyncio.wait_for(future, 1)
    assert answer.allowed and dict(answer.answers) == {"profile": "pay", "note": "", "notify": "false"}


async def test_a_program_answers_the_fields_with_the_click_and_a_wrong_answer_decides_nothing() -> None:
    pending = PendingApprovals()
    future = pending.register("tok", kind="tool", principal="assistant", scopes=("deploy",), form=FORM,
                              answers=initial_answers(FORM))
    assert pending.resolve("tok", ANSWER_ONCE, "u1", answers={"profile": "admin"}) is ApprovalOutcome.INVALID
    assert pending.pending("tok")
    assert pending.resolve("tok", ANSWER_ONCE, "u1", answers={"profile": "pay", "notify": True}) is ApprovalOutcome.RESOLVED
    assert dict((await asyncio.wait_for(future, 1)).answers)["notify"] == "true"


async def test_a_no_needs_no_valid_answers_and_the_change_control_is_never_an_answer() -> None:
    pending = PendingApprovals()
    future = pending.register("tok", kind="tool", principal="assistant", scopes=("deploy",), form=FORM)
    assert pending.resolve("tok", CHANGE_INPUTS_VALUE, "u1") is ApprovalOutcome.INVALID  # not an answer
    assert pending.resolve("tok", ANSWER_DENY, "u1", answers={"profile": "admin"}) is ApprovalOutcome.RESOLVED
    answer = await asyncio.wait_for(future, 1)
    assert not answer.allowed and not answer.answers


async def test_a_card_without_fields_has_nothing_to_change() -> None:
    pending = PendingApprovals()
    pending.register("tok", kind="tool", principal="assistant", scopes=("deploy",))
    assert pending.form_of("tok") is None
    assert pending.set_answers("tok", {"x": "1"}, "u1") is ApprovalOutcome.NOT_MINE
    assert pending.set_answers("gone", {"x": "1"}, "u1") is ApprovalOutcome.NOT_MINE


# -- the card as each channel draws it ---------------------------------------------


def _card(**over):
    from crucible.ports.chat.types import ApprovalCard

    return ApprovalCard(agent="assistant", headline="wants to run deploy.", tool="deploy",
                        inputs=FORM, answers=(("profile", "pay"), ("note", ""), ("notify", "false")), **over)


def _actions():
    from crucible.approvals import approval_actions

    return approval_actions("tok-1", offers=(300,))


def test_the_card_shows_what_is_chosen_among_its_facts_while_it_can_change() -> None:
    from crucible.approvals.card import card_layout, card_markdown

    layout = card_layout(_card())
    assert ("Access profile", "Payments (Custom)") in layout.facts and ("Notify", "no") in layout.facts
    assert not card_layout(_card(verdict="allowed_once")).facts == ()  # a decided card still shows what was chosen
    assert "Payments (Custom)" in card_markdown(_card())


def test_a_chat_gets_a_change_button_answering_nothing_while_the_fields_can_change() -> None:
    from crucible.approvals import APPROVAL_KEY
    from crucible.approvals.controls import card_controls
    from crucible.ports.chat.types import ApprovalCard

    change, *rest = card_controls(_card(), _actions())
    assert change.value == CHANGE_INPUTS_VALUE and change.context == {APPROVAL_KEY: "tok-1"} and len(rest) == 3
    assert len(card_controls(_card(verdict="denied"), _actions())) == 3
    assert len(card_controls(ApprovalCard(agent="a", headline="h"), _actions())) == 3


def test_slack_draws_the_change_button_and_the_form_with_its_option_groups() -> None:
    import json

    from crucible.gateways.slack.rendering import (
        build_confirmation_blocks,
        build_modal_view,
    )

    blocks = build_confirmation_blocks(_card(), _actions())
    buttons = [e for b in blocks if b["type"] == "actions" for e in b["elements"] if e["type"] == "button"]
    change = json.loads(buttons[0]["value"])
    assert buttons[0]["text"]["text"] == "Change…" and change["value"] == CHANGE_INPUTS_VALUE and change["approval"] == "tok-1"
    view = build_modal_view(Form(title="Listener", fields=(PROFILE,)), "state")
    (select,) = [b["element"] for b in view["blocks"] if b.get("type") == "input"]
    assert [g["label"]["text"] for g in select["option_groups"]] == ["Built-in", "Custom"]
    assert select["initial_option"]["value"] == "ro" and "options" not in select


def test_mattermost_writes_an_options_group_into_its_label() -> None:
    from crucible.gateways.mattermost.dialogs import build_dialog

    (element,) = build_dialog(Form(title="Listener", fields=(PROFILE,)), state="s")["elements"]
    assert element["options"] == [{"text": "Built-in · Read only", "value": "ro"}, {"text": "Custom · Payments", "value": "pay"}]
    assert element["default"] == "ro"


def test_a_card_with_fields_survives_the_store_and_the_wire() -> None:
    from crucible.gateways.journal import wire_card
    from crucible.ports.chat.interactions import (
        approval_card_from_json,
        approval_card_to_json,
        form_from_json,
        form_to_json,
    )

    card = _card()
    assert approval_card_from_json(approval_card_to_json(card)) == card
    assert form_from_json(form_to_json(FORM)) == FORM
    wired = wire_card(card)
    assert wired["answers"] == {"profile": "pay", "note": "", "notify": "false"}
    assert wired["inputs"][0]["options"] == [
        {"value": "ro", "label": "Read only", "group": "Built-in"}, {"value": "pay", "label": "Payments", "group": "Custom"},
    ]


def test_a_cards_form_state_goes_out_and_comes_back_and_no_other_form_reads_as_one() -> None:
    from crucible.approvals.controls import answers_said
    from crucible.interactions.callbacks import CardFormState

    state = CardFormState("tok-1", "assistant", whispered=True, channel_id="C1", thread_root_id="1.2")
    assert CardFormState.decode(state.encode()) == state
    assert CardFormState.decode("form-token") is None and CardFormState.decode("card-inputs:{not json") is None
    assert answers_said(replace(FORM, fields=(replace(PROFILE, value="pay"), NOTE, NOTIFY)), ["profile"]) == "Chosen — Access profile: Payments (Custom). Press Allow on the card to run with it."
