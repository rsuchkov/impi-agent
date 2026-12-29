# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The click that answers a request for a credential, on both gateways.

Three hops have to agree for an approval to work: the controls the broker builds
must carry the token, each platform's codec must find it again, and the receiver
must route it somewhere that checks who clicked. This file pins all three, and
in particular that a click from the wrong person changes nothing.
"""

import asyncio
from pathlib import Path

import aiohttp
import pytest

from crucible.approvals import (
    ANSWER_DENY,
    ANSWER_ONCE,
    APPROVAL_KEY,
    ApprovalOutcome,
    PendingApprovals,
    approval_actions,
)
from crucible.gateways.mattermost import MattermostCallbackCodec
from crucible.gateways.slack.rendering import (
    build_action_blocks,
    decode_action,
    decode_approval,
)
from crucible.interactions import (
    InteractionDispatcher,
    InteractionsServer,
    MappingPresence,
)
from crucible.interactions.pending_ui import CONFIRM_YES, PendingUiRequests
from crucible.ports.admission import ClickNotAdmitted, ClickOrigin, NotAdmitted
from crucible.ports.card_inputs import CardForm
from crucible.ports.chat.types import (
    ACTION_SELECT,
    CHANGE_INPUTS_VALUE,
    Choice,
    Form,
    FormField,
)
from crucible.ports.replica import ClickKind, ForwardedClick, Replica
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.presence import presence_of

APPROVER = "uid-roman"
STRANGER = "uid-someone-else"
WINDOWS = (60, 300)


def _actions(token: str = "tok-1"):
    return approval_actions(token, offers=WINDOWS)


# -- the controls --------------------------------------------------------------


def test_every_control_carries_the_token_it_answers() -> None:
    actions = _actions()
    assert [a.id for a in actions] == ["once", "grant", "deny"]
    assert all(a.context[APPROVAL_KEY] == "tok-1" for a in actions)
    dropdown = next(a for a in actions if a.kind == ACTION_SELECT)
    assert [c.label for c in dropdown.options] == ["1 min", "5 min"]
    assert [c.value for c in dropdown.options] == ["grant:60", "grant:300"]


# -- Mattermost ----------------------------------------------------------------


def test_the_mattermost_codec_finds_the_approval_in_the_context() -> None:
    codec = MattermostCallbackCodec()
    click = codec.parse_action(
        {
            "user_id": APPROVER,
            "context": {APPROVAL_KEY: "tok-1", "value": ANSWER_ONCE},
        }
    )
    assert (click.approval, click.value, click.user_id) == ("tok-1", ANSWER_ONCE, APPROVER)


def test_the_mattermost_codec_finds_a_pick_from_the_dropdown() -> None:
    codec = MattermostCallbackCodec()
    click = codec.parse_action(
        {"user_id": APPROVER, "context": {APPROVAL_KEY: "tok-1", "selected_option": "grant:300"}}
    )
    assert (click.approval, click.value) == ("tok-1", "grant:300")


def test_the_confirm_that_approves_a_tool_call_is_not_this_one() -> None:
    """The confusable case. `ask_user_confirm` and the gate in front of a tool
    call post their own Allow/Block on the same callback — they must stay on the
    ``token`` path, where any click in the conversation answers them."""
    codec = MattermostCallbackCodec()
    click = codec.parse_action(
        {"user_id": STRANGER, "context": {"token": "pending-tok", "value": CONFIRM_YES}}
    )
    assert click.approval == ""
    assert (click.token, click.value) == ("pending-tok", "Allow")


# -- Slack ---------------------------------------------------------------------


def test_slack_round_trips_the_token_through_a_button_and_a_menu() -> None:
    """Slack has no free-form callback context: a button hides it in its value
    and a menu in the block id, so both paths have to be decodable."""
    blocks = build_action_blocks("approve?", _actions())
    elements = [e for b in blocks if b.get("type") == "actions" for e in b["elements"]]
    block_id = next(b["block_id"] for b in blocks if b.get("type") == "actions")

    button = next(e for e in elements if e["type"] == "button")
    assert decode_approval(button) == "tok-1"

    menu = dict(next(e for e in elements if e["type"] == "static_select"))
    menu["block_id"] = block_id  # Slack echoes the containing block's id on a pick
    menu["selected_option"] = {"value": "grant:300"}
    assert decode_approval(menu) == "tok-1"
    assert decode_action(menu)[2] == "grant:300"


def test_a_slack_click_that_is_not_an_approval_decodes_as_none() -> None:
    from crucible.ports.chat.types import Action

    blocks = build_action_blocks(
        "pick", [Action(id="a", label="Yes", value="Yes", context={"token": "t"})]
    )
    button = blocks[-1]["elements"][0]
    assert decode_approval(button) == ""


# -- the dispatcher ------------------------------------------------------------


def _dispatcher(store, approvals: PendingApprovals | None, **replicated) -> InteractionDispatcher:
    return InteractionDispatcher(
        store,
        presence_of(object()),  # type: ignore[arg-type]  # structural test double
        PendingUiRequests(),
        store,
        approvals=approvals,
        **replicated,
    )


class _Replicas:
    def __init__(self, urls: dict[str, str]) -> None:
        self.urls = urls

    async def claim_conversation(self, agent, conversation, replica, *, take=False):
        raise AssertionError("not asked by a click")

    async def replica_url(self, replica):
        return self.urls.get(replica)


class _Clicks:
    def __init__(self, answer: ForwardedClick) -> None:
        self.answer = answer
        self.sent: list[tuple] = []
        self.answers: list = []  # the card answers each forwarded click carried (None for none)
        self.card_form: CardForm | None = None  # what ask_card_form answers

    async def forward_click(self, url, kind, token, value, user_id, gateway, *, origin=None, answers=None):
        self.sent.append((url, kind, token, value, user_id, gateway))
        self.answers.append(answers)
        return self.answer

    async def ask_card_form(self, url, token, user_id, gateway):
        self.sent.append((url, "card_form", token, user_id, gateway))
        return self.card_form

    async def ask_may_answer(self, url, token, user_id, gateway):
        self.sent.append((url, "may_answer", token, user_id, gateway))
        return self.answer is ForwardedClick.RESOLVED


async def test_a_click_on_another_replicas_question_is_handed_to_that_replica(tmp_path: Path) -> None:
    """The token names the replica that minted it; nothing waits for it here,
    so the click goes where the question is — and its answer comes back as if
    the question had been here. A token of our own, or of a replica that is
    gone, is answered here: retired."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    clicks = _Clicks(ForwardedClick.RESOLVED)
    dispatcher = _dispatcher(
        store, PendingApprovals(),
        replica=Replica("a1", "http://pod-a:8428"),
        replicas=_Replicas({"a1": "http://pod-a:8428", "b2": "http://pod-b:8428"}), clicks=clicks,
    )
    try:
        assert await dispatcher.resolve_approval("b2.tok", ANSWER_ONCE, APPROVER, origin=ClickOrigin(user_id=APPROVER)) is ApprovalOutcome.RESOLVED
        assert clicks.sent == [("http://pod-b:8428", ClickKind.APPROVAL, "b2.tok", ANSWER_ONCE, APPROVER, "")]
        clicks.answer = ForwardedClick.NOT_ALLOWED
        assert await dispatcher.resolve_approval("b2.tok", ANSWER_ONCE, STRANGER, origin=ClickOrigin(user_id=STRANGER)) is ApprovalOutcome.NOT_ALLOWED
        clicks.answer = ForwardedClick.RESOLVED
        assert await dispatcher.resolve_pending("b2.tok2", "yes", origin=ClickOrigin()) is True
        assert clicks.sent[-1] == ("http://pod-b:8428", ClickKind.PENDING, "b2.tok2", "yes", "", "")
        clicks.answer = ForwardedClick.NOT_MINE
        assert await dispatcher.resolve_pending("b2.tok3", "yes", origin=ClickOrigin()) is False
        # Whether a person may answer is asked the same way, before a card is shown.
        clicks.answer = ForwardedClick.RESOLVED
        assert await dispatcher.may_answer("b2.tok4", APPROVER, gateway="http") is True
        assert clicks.sent[-1] == ("http://pod-b:8428", "may_answer", "b2.tok4", APPROVER, "http")
        clicks.answer = ForwardedClick.NOT_ALLOWED
        assert await dispatcher.may_answer("b2.tok4", STRANGER) is False
        sent = len(clicks.sent)
        assert await dispatcher.may_answer("a1.tok", APPROVER) is False and await dispatcher.may_answer("c3.tok", APPROVER) is False
        assert len(clicks.sent) == sent
        # Our own token nobody waits for, an untagged one, a gone replica's: not forwarded.
        assert await dispatcher.resolve_approval("a1.tok", ANSWER_ONCE, APPROVER, origin=ClickOrigin(user_id=APPROVER)) is ApprovalOutcome.NOT_MINE
        assert await dispatcher.resolve_approval("tok", ANSWER_ONCE, APPROVER, origin=ClickOrigin(user_id=APPROVER)) is ApprovalOutcome.NOT_MINE
        assert await dispatcher.resolve_pending("c3.tok", "yes", origin=ClickOrigin()) is False
        assert len(clicks.sent) == sent
    finally:
        await store.close()


async def test_a_click_the_other_replica_did_not_take_leaves_the_question_waiting(tmp_path: Path) -> None:
    """The replica the token names is known and did not answer: not ``NOT_MINE``
    — that would retire the card while the question still waits there."""
    class _Down(_Clicks):
        async def forward_click(self, url, kind, token, value, user_id, gateway, *, origin=None, answers=None):
            raise ConnectionError("pod-b is restarting")

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    dispatcher = _dispatcher(
        store, PendingApprovals(),
        replica=Replica("a1", "http://pod-a:8428"),
        replicas=_Replicas({"a1": "http://pod-a:8428", "b2": "http://pod-b:8428"}), clicks=_Down(ForwardedClick.RESOLVED),
    )
    try:
        assert await dispatcher.resolve_approval("b2.tok", ANSWER_ONCE, APPROVER, origin=ClickOrigin(user_id=APPROVER)) is ApprovalOutcome.UNREACHABLE
        assert await dispatcher.resolve_pending("b2.tok2", "yes", origin=ClickOrigin()) is False
    finally:
        await store.close()


async def test_without_a_broker_an_approval_click_is_nobody_s(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        dispatcher = _dispatcher(store, None)
        assert await dispatcher.resolve_approval("tok-1", ANSWER_ONCE, APPROVER, origin=ClickOrigin(user_id=APPROVER)) is ApprovalOutcome.NOT_MINE
    finally:
        await store.close()


async def test_the_dispatcher_forwards_to_the_registry(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    try:
        dispatcher = _dispatcher(store, approvals)
        future = approvals.register(
            "tok-1", kind="secret", principal="assistant",
            scopes=("github-token",), approvers=frozenset({APPROVER}),
        )
        assert (
            await dispatcher.resolve_approval("tok-1", ANSWER_DENY, STRANGER, origin=ClickOrigin(user_id=STRANGER)) is ApprovalOutcome.NOT_ALLOWED
        )
        assert not future.done()
        # A gateway asks the same question before it shows the card.
        assert await dispatcher.may_answer("tok-1", APPROVER) is True
        assert await dispatcher.may_answer("tok-1", STRANGER) is False
        assert await dispatcher.resolve_approval("tok-1", ANSWER_DENY, APPROVER, origin=ClickOrigin(user_id=APPROVER)) is ApprovalOutcome.RESOLVED
        assert (await future).allowed is False
    finally:
        await store.close()


# -- the fields on a card (K187) -------------------------------------------------


def _deploy_form() -> Form:
    return Form(title="Deploy", fields=(
        FormField(name="env", label="Environment", type="select", choices=(
            Choice("Staging", "stg", "Built-in"), Choice("Production", "prod", "Custom"),
        )),
    ))


def _register_card(approvals: PendingApprovals, token: str = "tok-1") -> list[dict]:
    """A deploy card with one field, answerable by APPROVER; what each change told the card."""
    told: list[dict] = []
    approvals.register(
        token, kind="tool", principal="assistant", scopes=("deploy",), approvers=frozenset({APPROVER}),
        form=_deploy_form(), answers={"env": "stg"}, on_answers=lambda a: told.append(dict(a)),
    )
    return told


def _origin(user_id: str = APPROVER) -> ClickOrigin:
    return ClickOrigin(user_id=user_id)


async def test_a_cards_fields_are_opened_and_changed_here_by_whoever_may_answer_it(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    try:
        dispatcher = _dispatcher(store, approvals)
        told = _register_card(approvals)
        opened = await dispatcher.card_form("tok-1", APPROVER)
        assert opened is not None and opened.agent == "assistant"
        assert [(f.name, f.value) for f in opened.form.fields] == [("env", "stg")]  # what is chosen now
        # Somebody the card is not addressed to has nothing to change, nor has
        # anybody on a card nobody waits for.
        assert await dispatcher.card_form("tok-1", STRANGER) is None
        assert await dispatcher.card_form("long-gone", APPROVER) is None
        assert await dispatcher.card_form("", APPROVER) is None
        assert await dispatcher.set_card_answers("tok-1", {"env": "prod"}, STRANGER, origin=_origin(STRANGER)) is ApprovalOutcome.NOT_ALLOWED
        assert await dispatcher.set_card_answers("tok-1", {"env": "nope"}, APPROVER, origin=_origin()) is ApprovalOutcome.INVALID
        assert await dispatcher.set_card_answers("tok-1", {"other": "x"}, APPROVER, origin=_origin()) is ApprovalOutcome.INVALID
        assert told == []
        assert await dispatcher.set_card_answers("tok-1", {"env": "prod"}, APPROVER, origin=_origin()) is ApprovalOutcome.CHANGED
        assert told == [{"env": "prod"}] and approvals.pending("tok-1")  # nothing decided
        opened = await dispatcher.card_form("tok-1", APPROVER)
        assert opened is not None and opened.form.fields[0].value == "prod"
        assert await dispatcher.set_card_answers("long-gone", {"env": "prod"}, APPROVER, origin=_origin()) is ApprovalOutcome.NOT_MINE
        # Once answered, the card has nothing left to change.
        assert await dispatcher.resolve_approval("tok-1", ANSWER_ONCE, APPROVER, origin=_origin()) is ApprovalOutcome.RESOLVED
        assert await dispatcher.card_form("tok-1", APPROVER) is None
        assert await dispatcher.set_card_answers("tok-1", {"env": "stg"}, APPROVER, origin=_origin()) is ApprovalOutcome.NOT_MINE
    finally:
        await store.close()


async def test_a_card_without_fields_and_an_engine_without_approvals_have_nothing_to_change(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    try:
        approvals.register("tok-1", kind="tool", principal="assistant", scopes=("deploy",), approvers=frozenset({APPROVER}))
        dispatcher = _dispatcher(store, approvals)
        assert await dispatcher.card_form("tok-1", APPROVER) is None
        assert await dispatcher.set_card_answers("tok-1", {"env": "prod"}, APPROVER, origin=_origin()) is ApprovalOutcome.NOT_MINE
        bare = _dispatcher(store, None)
        assert await bare.card_form("tok-1", APPROVER) is None
        assert await bare.set_card_answers("tok-1", {"env": "prod"}, APPROVER, origin=_origin()) is ApprovalOutcome.NOT_MINE
    finally:
        await store.close()


async def test_a_change_of_a_cards_fields_is_judged_by_the_person_and_asked_of_the_admission(tmp_path: Path) -> None:
    class _Refuses:
        def __init__(self) -> None:
            self.asked: list = []

        async def admit(self, agent, msg):
            self.asked.append((agent, msg.user_id, msg.text))
            return NotAdmitted("sign in first", code="not_admitted")

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    try:
        # Under their Slack id the approver is themselves; an unknown Slack id is a stranger.
        approvals.register("tok-2", kind="tool", principal="assistant", scopes=("deploy",), approvers=frozenset({"roman.s"}), form=_deploy_form())
        people = _dispatcher(store, approvals, people=_People())
        assert await people.card_form("tok-2", "U0123", gateway="slack") is not None
        assert await people.card_form("tok-2", "U0999", gateway="slack") is None
        # A change is a click on the card: one the admission does not admit changes nothing.
        told = _register_card(approvals)
        admission = _Refuses()
        dispatcher = _dispatcher(store, approvals, admission=admission)
        with pytest.raises(ClickNotAdmitted):
            await dispatcher.set_card_answers("tok-1", {"env": "prod"}, APPROVER, origin=_origin())
        assert admission.asked == [("assistant", APPROVER, CHANGE_INPUTS_VALUE)]
        assert told == []
    finally:
        await store.close()


async def test_a_cards_fields_on_another_replica_are_asked_and_changed_there(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    clicks = _Clicks(ForwardedClick.CHANGED)
    dispatcher = _dispatcher(
        store, PendingApprovals(),
        replica=Replica("a1", "http://pod-a:8428"),
        replicas=_Replicas({"a1": "http://pod-a:8428", "b2": "http://pod-b:8428"}), clicks=clicks,
    )
    try:
        assert await dispatcher.card_form("b2.tok", APPROVER, gateway="slack") is None
        clicks.card_form = CardForm("assistant", _deploy_form())
        assert await dispatcher.card_form("b2.tok", APPROVER, gateway="slack") == CardForm("assistant", _deploy_form())
        assert clicks.sent[-1] == ("http://pod-b:8428", "card_form", "b2.tok", APPROVER, "slack")
        origin = ClickOrigin(user_id=APPROVER, gateway="slack")
        assert await dispatcher.set_card_answers("b2.tok", {"env": "prod"}, APPROVER, gateway="slack", origin=origin) is ApprovalOutcome.CHANGED
        assert clicks.sent[-1] == ("http://pod-b:8428", ClickKind.APPROVAL, "b2.tok", CHANGE_INPUTS_VALUE, APPROVER, "slack")
        assert clicks.answers[-1] == {"env": "prod"}
        clicks.answer = ForwardedClick.INVALID
        assert await dispatcher.set_card_answers("b2.tok", {"env": "nope"}, APPROVER, gateway="slack", origin=origin) is ApprovalOutcome.INVALID
        # An answer with the click carries its answers along too.
        clicks.answer = ForwardedClick.RESOLVED
        assert await dispatcher.resolve_approval("b2.tok", ANSWER_ONCE, APPROVER, origin=origin, answers={"env": "stg"}) is ApprovalOutcome.RESOLVED
        assert clicks.sent[-1][3] == ANSWER_ONCE and clicks.answers[-1] == {"env": "stg"}
        # Our own token nobody waits for, an untagged one, a gone replica's: nothing asked elsewhere.
        sent = len(clicks.sent)
        for token in ("a1.tok", "tok", "c3.tok"):
            assert await dispatcher.card_form(token, APPROVER) is None
            assert await dispatcher.set_card_answers(token, {"env": "prod"}, APPROVER, origin=origin) is ApprovalOutcome.NOT_MINE
        assert len(clicks.sent) == sent
    finally:
        await store.close()


async def test_a_replica_that_does_not_answer_leaves_the_cards_fields_as_they_were(tmp_path: Path) -> None:
    class _Down(_Clicks):
        async def forward_click(self, url, kind, token, value, user_id, gateway, *, origin=None, answers=None):
            raise ConnectionError("pod-b is restarting")

        async def ask_card_form(self, url, token, user_id, gateway):
            raise ConnectionError("pod-b is restarting")

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    dispatcher = _dispatcher(
        store, PendingApprovals(),
        replica=Replica("a1", "http://pod-a:8428"),
        replicas=_Replicas({"a1": "http://pod-a:8428", "b2": "http://pod-b:8428"}), clicks=_Down(ForwardedClick.RESOLVED),
    )
    try:
        assert await dispatcher.card_form("b2.tok", APPROVER) is None
        assert await dispatcher.set_card_answers("b2.tok", {"env": "prod"}, APPROVER, origin=_origin()) is ApprovalOutcome.UNREACHABLE
    finally:
        await store.close()


# -- the receiver --------------------------------------------------------------


async def _receiver(store, approvals: PendingApprovals) -> InteractionsServer:
    server = InteractionsServer(
        _dispatcher(store, approvals),
        MattermostCallbackCodec(),
        MappingPresence({}),
        host="127.0.0.1",
        port=0,
    )
    await server.start()
    return server


async def _click(port: int, token: str, value: str, user_id: str) -> dict:
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"http://127.0.0.1:{port}/interact",
            json={"user_id": user_id, "context": {APPROVAL_KEY: token, "value": value}},
        ) as response:
            assert response.status == 200
            return await response.json()


async def test_an_approver_s_click_answers_and_changes_no_message(tmp_path: Path) -> None:
    """The broker rewrites the card itself once it has the answer, so the
    callback response must leave the message alone rather than race it."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    server = await _receiver(store, approvals)
    try:
        future = approvals.register(
            "tok-1", kind="secret", principal="assistant",
            scopes=("github-token",), approvers=frozenset({APPROVER}),
        )
        assert await _click(server.port, "tok-1", ANSWER_ONCE, APPROVER) == {}
        answer = await asyncio.wait_for(future, timeout=1)
        assert (answer.allowed, answer.grant_s, answer.approver) == (True, 0, APPROVER)
    finally:
        await server.stop()
        await store.close()


async def test_a_stranger_s_click_is_told_off_and_leaves_the_card_live(
    tmp_path: Path,
) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    server = await _receiver(store, approvals)
    try:
        future = approvals.register(
            "tok-1", kind="secret", principal="assistant",
            scopes=("github-token",), approvers=frozenset({APPROVER}),
        )
        body = await _click(server.port, "tok-1", ANSWER_ONCE, STRANGER)
        # Ephemeral: only the person who clicked sees it, and the buttons stay
        # up for the person the request was actually addressed to.
        assert "approver" in body["ephemeral_text"]
        assert not future.done()
        assert approvals.pending("tok-1")
    finally:
        await server.stop()
        await store.close()


async def test_a_click_on_a_dead_request_retires_the_buttons(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server = await _receiver(store, PendingApprovals())
    try:
        body = await _click(server.port, "long-gone", ANSWER_ONCE, APPROVER)
        assert "no longer active" in body["update"]["message"]
    finally:
        await server.stop()
        await store.close()


async def test_a_window_picked_from_the_dropdown_reaches_the_broker(
    tmp_path: Path,
) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    server = await _receiver(store, approvals)
    try:
        future = approvals.register(
            "tok-1", kind="secret", principal="assistant",
            scopes=("github-token",), approvers=frozenset({APPROVER}),
        )
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"http://127.0.0.1:{server.port}/interact",
                json={
                    "user_id": APPROVER,
                    "context": {APPROVAL_KEY: "tok-1", "selected_option": "grant:300"},
                },
            ) as response:
                assert response.status == 200
        answer = await asyncio.wait_for(future, timeout=1)
        assert (answer.allowed, answer.grant_s) == (True, 300)
    finally:
        await server.stop()
        await store.close()


class _People:
    """One person under two ids: a caller's key on http, a Slack id on Slack."""

    def key(self, gateway: str, user_id: str) -> str:
        return {("slack", "U0123"): "roman.s"}.get((gateway, user_id), user_id)


async def test_a_click_is_judged_by_the_person_not_the_platform_id(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    try:
        dispatcher = _dispatcher(store, approvals, people=_People())
        approvals.register("tok-1", kind="tool", principal="assistant", scopes=("t",), approvers=frozenset({"roman.s"}))
        # The same person from Slack, under their Slack id — allowed; a Slack id
        # the application does not know is still a stranger.
        assert await dispatcher.resolve_approval(
            "tok-1", ANSWER_DENY, "U0999", gateway="slack", origin=ClickOrigin(user_id="U0999", gateway="slack"),
        ) is ApprovalOutcome.NOT_ALLOWED
        assert await dispatcher.resolve_approval(
            "tok-1", ANSWER_ONCE, "U0123", gateway="slack", origin=ClickOrigin(user_id="U0123", gateway="slack"),
        ) is ApprovalOutcome.RESOLVED
    finally:
        await store.close()


def test_a_mattermost_click_brings_the_controls_id_label_and_data() -> None:
    from crucible.gateways.mattermost import MattermostCallbackCodec

    click = MattermostCallbackCodec().parse_action({
        "context": {"token": "t", "value": "plan-approve:fd01", "id": "approve", "label": "Approve", "data": "fd01"},
        "user_id": "u1", "post_id": "p1",
    })
    assert (click.value, click.label, click.action_id, click.data) == ("plan-approve:fd01", "Approve", "approve", "fd01")
    bare = MattermostCallbackCodec().parse_action({"context": {"token": "t", "value": "yes"}, "user_id": "u1"})
    assert (bare.label, bare.action_id, bare.data) == ("", "", "")
