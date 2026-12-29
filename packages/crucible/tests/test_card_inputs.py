# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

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

    fields = {"inputs": FORM, "answers": (("profile", "pay"), ("note", ""), ("notify", "false")), **over}
    return ApprovalCard(agent="assistant", headline="wants to run deploy.", tool="deploy", **fields)


def _actions():
    from crucible.approvals import approval_actions

    return approval_actions("tok-1", offers=(300,))


def test_the_card_keeps_what_is_chosen_apart_from_its_facts() -> None:
    from crucible.approvals.card import (
        card_answers_markdown,
        card_layout,
        card_markdown,
    )

    layout = card_layout(_card())
    assert layout.answers == (("Access profile", "Payments (Custom)"), ("Note", ""), ("Notify", "no"))
    assert all(label not in dict(layout.facts) for label, _ in layout.answers)
    assert "Payments (Custom)" in card_markdown(_card())  # a chat drawing no button shows them among the facts
    assert "Payments (Custom)" not in card_markdown(_card(), with_answers=False)
    assert "**Access profile:** `Payments (Custom)`" in card_answers_markdown(_card())


def test_a_chat_gets_a_change_button_labelled_as_the_form_says_while_the_fields_can_change() -> None:
    from crucible.approvals import APPROVAL_KEY
    from crucible.approvals.controls import change_inputs_action
    from crucible.ports.chat.types import ApprovalCard

    change = change_inputs_action(_card(), _actions())
    assert change is not None
    assert (change.label, change.value, change.context) == ("Change…", CHANGE_INPUTS_VALUE, {APPROVAL_KEY: "tok-1"})
    labelled = _card(inputs=replace(FORM, open_label="Change profile…"))
    assert change_inputs_action(labelled, _actions()).label == "Change profile…"  # type: ignore[union-attr]
    assert change_inputs_action(_card(verdict="denied"), _actions()) is None
    assert change_inputs_action(ApprovalCard(agent="a", headline="h"), _actions()) is None
    assert change_inputs_action(_card(), []) is None  # an answered card has nothing to click
    assert change_inputs_action(_card(inputs=replace(FORM, open_label="  ")), _actions()).label == "Change…"  # type: ignore[union-attr]
    assert change_inputs_action(_card(inputs=Form(title="x", fields=())), _actions()) is None


def test_a_card_form_whose_button_label_a_chat_cannot_draw_whole_is_refused() -> None:
    check_card_form(replace(FORM, open_label="x" * 75))
    with pytest.raises(ValueError, match="open_label"):
        check_card_form(replace(FORM, open_label="x" * 76))


def test_slack_draws_the_answers_with_their_button_above_allow_and_deny() -> None:
    import json

    from crucible.gateways.slack.rendering import (
        build_confirmation_blocks,
        build_modal_view,
    )

    blocks = build_confirmation_blocks(_card(inputs=replace(FORM, open_label="Change profile…")), _actions())
    (chosen,) = [b for b in blocks if b.get("accessory")]
    assert "*Access profile:* Payments (Custom)" in chosen["text"]["text"]
    change = json.loads(chosen["accessory"]["value"])
    assert chosen["accessory"]["text"]["text"] == "Change profile…"
    assert change["value"] == CHANGE_INPUTS_VALUE and change["approval"] == "tok-1"
    facts = [f["text"] for b in blocks for f in b.get("fields", ())]
    assert not any("Access profile" in f for f in facts)
    decisions = blocks[-1]
    assert decisions["type"] == "actions" and len(decisions["elements"]) == 3
    assert blocks.index(chosen) < len(blocks) - 1
    ids = [chosen["accessory"]["action_id"], *(e["action_id"] for e in decisions["elements"])]
    assert len(set(ids)) == len(ids)
    # Long answers Slack escapes are split like a passage, the button on the first.
    notes = tuple(FormField(name=f"n{i}", label="Note", type="textarea", optional=True) for i in range(20))
    long = _card(inputs=Form(title="x", fields=notes), answers=tuple((f"n{i}", "<&>" * 66) for i in range(20)))
    sections = [b for b in build_confirmation_blocks(long, _actions()) if b.get("text", {}).get("text", "").startswith("*Note")]
    assert len(sections) > 1 and "accessory" in sections[0] and all(len(b["text"]["text"]) <= 3000 for b in sections)
    # Answered: no button, what was chosen is a fact again.
    answered = build_confirmation_blocks(_card(verdict="allowed_once"), [])
    assert not any(b.get("accessory") for b in answered)
    assert any("Access profile" in f["text"] for b in answered for f in b.get("fields", ()))

    view = build_modal_view(Form(title="Listener", fields=(PROFILE,)), "state")
    (select,) = [b["element"] for b in view["blocks"] if b.get("type") == "input"]
    assert [g["label"]["text"] for g in select["option_groups"]] == ["Built-in", "Custom"]
    assert select["initial_option"]["value"] == "ro" and "options" not in select


class _MattermostDriver:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        driver = self

        class Posts:
            async def create_post(self, **post):
                driver.calls.append(("create_post", post))
                return {"id": "p1"}

            async def create_post_ephemeral(self, user_id, post):
                driver.calls.append(("create_post_ephemeral", post))
                return {"id": "eph-1"}

            async def patch_post(self, post_id, **options):
                driver.calls.append(("patch_post", options))
                return {"id": post_id}

        self.posts = Posts()


async def test_mattermost_draws_the_answers_with_their_button_in_an_attachment_above_allow_and_deny() -> None:
    from crucible.approvals import APPROVAL_KEY
    from crucible.gateways.mattermost.client import MattermostChatClient
    from crucible.interactions.callbacks import WHISPERED_KEY
    from crucible.ports.chat.types import ConversationRef

    driver = _MattermostDriver()
    client = MattermostChatClient(driver)  # type: ignore[arg-type]
    ref = ConversationRef(channel_id="C1", conversation_id="1.2", message_id="1.2", thread_root_id="1.2")
    card = _card(inputs=replace(FORM, open_label="Change profile…"))
    await client.post_confirmation(ref, card, _actions(), callback_url="http://engine/i")
    await client.whisper_confirmation(ref, "u9", card, _actions(), callback_url="http://engine/i")
    await client.update_confirmation("p1", _card(verdict="allowed_once"), None)
    (_, posted), (_, whispered), (_, answered) = driver.calls
    for post in (posted, whispered):
        chosen, decisions = post["props"]["attachments"]
        assert "**Access profile:** `Payments (Custom)`" in chosen["text"]
        assert [a["name"] for a in chosen["actions"]] == ["Change profile…"]
        assert len(decisions["actions"]) == 3
        assert "Payments (Custom)" not in post["message"]
        ids = [a["id"] for a in (*chosen["actions"], *decisions["actions"])]
        assert len(set(ids)) == len(ids)
    contexts = [a["integration"]["context"] for att in whispered["props"]["attachments"] for a in att["actions"]]
    assert all(c[WHISPERED_KEY] and c[APPROVAL_KEY] == "tok-1" for c in contexts)
    # Answered: no buttons, what was chosen back among the facts.
    assert answered["props"] == {"attachments": []} and "Payments (Custom)" in answered["message"]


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
