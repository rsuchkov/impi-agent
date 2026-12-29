# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the replicas hand each other over the hub: a turn, a click."""

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import pytest

from crucible.approvals import ApprovalOutcome
from crucible.attachments import AttachmentStore
from crucible.gateways.http import HttpHub, HubForwarder, InternalRoutes, TokenCallers
from crucible.gateways.http.internal import (
    CARD_FORM_PATH,
    CLICKS_PATH,
    TURNS_PATH,
    ForwardFailed,
    awaiting_from_wire,
    awaiting_to_wire,
    message_from_wire,
    message_to_wire,
    take_back_turn_left,
)
from crucible.interactions import AgentSink
from crucible.interactions.presence import MappingPresence
from crucible.ports.admission import CLICK_APPROVAL, CLICK_PENDING
from crucible.ports.card_inputs import CardForm
from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.chat.types import (
    CHANGE_INPUTS_VALUE,
    KIND_THREAD,
    ApprovalCard,
    Attachment,
    Choice,
    ConversationRef,
    EventReport,
    Form,
    FormField,
    IncomingMessage,
    PreviewRow,
    QuotedMessage,
)
from crucible.ports.engine_turn import requested_result
from crucible.ports.replica import ClickKind, ForwardedClick
from crucible.ports.turn import (
    AWAITING_CONFIRMATION,
    AWAITING_QUESTION,
    Awaiting,
    TurnScope,
    TurnSecrets,
)
from crucible.testing.chat import FakeChat
from tests.test_http_hub import FakeDirectory, FakeDispatcher, FakeSink


def _message(tmp_path: Path) -> IncomingMessage:
    file = tmp_path / "notes.txt"
    file.write_bytes(b"hello from pod a")
    return IncomingMessage(
        ref=ConversationRef(channel_id="C1", conversation_id="1700.1", message_id="1700.9", thread_root_id="1700.1"),
        text="please look", user_id="U1", username="alice",
        timestamp=datetime(2026, 10, 24, 10, 0, tzinfo=timezone.utc), kind=KIND_THREAD,
        mentioned=True, gateway="slack", hop_depth=1,
        attachments=(Attachment(name="notes.txt", path=str(file), mime="text/plain", size=16),),
        turn=TurnScope(turn_id="t-1", secrets=TurnSecrets({"jira": "s3cret"}), attributes={"engine_turn": "1"}, flags={"x"}),
        quoted=QuotedMessage(author="bob", text="the original"),
        engine_started=True, event=EventReport(source="ci", text="build failed"),
        raw={"platform": {"ts": "1700.9"}},
    )


def test_a_message_goes_over_the_wire_whole_but_for_its_secrets_and_its_files_paths(tmp_path: Path) -> None:
    msg = _message(tmp_path)
    wire = message_to_wire(msg)
    assert "s3cret" not in str(wire)  # a turn's secrets stay behind
    assert wire["attachments"][0]["name"] == "notes.txt" and "data" in wire["attachments"][0]
    back = message_from_wire(wire, (Attachment(name="notes.txt", path="/pod-b/notes.txt", mime="text/plain", size=16),))
    assert back.ref == msg.ref and back.text == msg.text and back.timestamp == msg.timestamp
    assert (back.user_id, back.username, back.kind, back.mentioned, back.gateway, back.hop_depth) == (
        "U1", "alice", KIND_THREAD, True, "slack", 1
    )
    assert back.quoted == msg.quoted and back.event == msg.event and back.engine_started
    assert back.turn is not None and back.turn.turn_id == "t-1" and back.turn.attributes == {"engine_turn": "1"}
    assert back.turn.flags == {"x"} and back.turn.secrets.get("jira") is None
    assert back.turn.nobody_waits is False
    # Whether anybody waits in the turn goes with it: the owner raises no card nobody will answer.
    away = replace(msg, turn=replace(msg.turn, nobody_waits=True))  # type: ignore[arg-type]
    assert message_from_wire(message_to_wire(away)).turn.nobody_waits is True  # type: ignore[union-attr]
    # And what already waits on a person, so the owner's list goes on from it.
    waited = Awaiting(kind=AWAITING_QUESTION, tool="ask_user_select", question="Who reviews?")
    away.turn.add_awaiting(waited)  # type: ignore[union-attr]
    assert message_from_wire(message_to_wire(away)).turn.awaiting == [waited]  # type: ignore[union-attr]
    assert back.attachments[0].path == "/pod-b/notes.txt"  # as saved on the receiving side
    assert back.raw == {"platform": {"ts": "1700.9"}}


async def _hub(tmp_path: Path, token: str = "shared", **kw) -> tuple[HttpHub, FakeSink, FakeDispatcher, FakeChat]:
    sink, chat = FakeSink(kw.pop("script", _acted)), FakeChat()
    dispatcher = FakeDispatcher()
    presence = MappingPresence({"helper": AgentSink(sink=sink, gateways={"slack": chat, "mattermost": FakeChat()}, default="mattermost")})
    internal = InternalRoutes(
        token, presence, dispatcher=dispatcher,  # type: ignore[arg-type]  # structural test double
        attachments=AttachmentStore(tmp_path / "files", max_bytes=1024),
        keying=kw.pop("keying", None),
    )
    hub = HttpHub("127.0.0.1", 0, TokenCallers({}), directory=FakeDirectory(), max_wait_s=0.2, routes=internal.routes)
    await hub.start()
    return hub, sink, dispatcher, chat


async def _acted(msg, chat):
    _CHATS.append(chat)
    return TurnOutcome.ACTED


_CHATS: list = []


async def test_a_forwarded_turn_runs_on_the_owner_through_the_gateways_chat_and_answers_with_its_outcome(tmp_path: Path) -> None:
    hub, sink, _, slack = await _hub(tmp_path)
    forwarder = HubForwarder("shared")
    try:
        outcome = await forwarder.forward_turn(f"http://127.0.0.1:{hub.port}", "helper", [_message(tmp_path)])
        assert outcome is TurnOutcome.ACTED
        assert len(sink.submitted) == 1
        got = sink.submitted[0]
        assert got.text == "please look" and got.gateway == "slack" and got.ref.message_id == "1700.9"
        assert _CHATS[-1] is slack  # the owner answers through the gateway the message came by
        # The file travelled as bytes and was written into this replica's store.
        assert Path(got.attachments[0].path).read_bytes() == b"hello from pod a"
        assert str(tmp_path / "files") in got.attachments[0].path
    finally:
        await forwarder.aclose()
        await hub.stop()


def test_what_waited_on_a_person_goes_over_the_wire_whole_card_and_all() -> None:
    card = ApprovalCard(
        agent="helper", headline="wants to run transition_issue.", title="IPA-7 → Done", tool="transition_issue",
        display_name="Move an issue", fields=(PreviewRow("status", "Done", before="In progress"),),
        block_label="Arguments", block='{"issue": "IPA-7"}', block_language="json", danger=True,
    )
    entries = [
        Awaiting(kind=AWAITING_CONFIRMATION, tool="transition_issue", args={"issue": "IPA-7", "n": [1, 2]}, card=card),
        Awaiting(kind=AWAITING_QUESTION, tool="ask_user_buttons", question="Ship it?", options=("Yes", "No")),
    ]
    assert [awaiting_from_wire(json.loads(json.dumps(awaiting_to_wire(e)))) for e in entries] == entries
    # A card of a kind the engine does not make stays behind; the rest goes.
    odd = Awaiting(kind=AWAITING_CONFIRMATION, tool="x", card=object())
    assert awaiting_from_wire(awaiting_to_wire(odd)) == Awaiting(kind=AWAITING_CONFIRMATION, tool="x")


async def test_a_forwarded_turn_brings_back_what_its_tools_left_on_the_turn(tmp_path: Path) -> None:
    """The flags and what waited on a person, put back on the message's own
    scope here: the result the replica the turn came from answers with is the
    one it would have been had the turn run there."""
    waited = Awaiting(kind=AWAITING_QUESTION, tool="ask_user_buttons", args={"q": "Ship it?"}, question="Ship it?", options=("Yes", "No"))

    async def gated(msg, chat):
        assert msg.turn.nobody_waits  # the owner knows nobody waits
        msg.turn.flag("checked")
        msg.turn.add_awaiting(waited)
        return TurnOutcome.REPLIED

    hub, _, _, _ = await _hub(tmp_path, script=gated)
    forwarder = HubForwarder("shared")
    try:
        msg = _message(tmp_path)
        msg = replace(msg, turn=replace(msg.turn, nobody_waits=True))  # type: ignore[arg-type]
        assert await forwarder.forward_turn(f"http://127.0.0.1:{hub.port}", "helper", [msg]) is TurnOutcome.REPLIED
        assert msg.turn is not None and msg.turn.flags == {"x", "checked"} and msg.turn.awaiting == [waited]
        result = requested_result(TurnOutcome.REPLIED, msg)
        assert result.flags == frozenset({"x", "checked"}) and result.awaiting == (waited,)
    finally:
        await forwarder.aclose()
        await hub.stop()


def test_an_owner_that_says_nothing_of_the_turn_leaves_the_scope_as_it_was(tmp_path: Path) -> None:
    msg = _message(tmp_path)
    for said in (None, "nonsense", [None], [{}]):
        take_back_turn_left([msg], said)
    assert msg.turn is not None and msg.turn.flags == {"x"} and msg.turn.awaiting == []


async def test_a_forwarded_click_is_answered_by_the_dispatcher_here(tmp_path: Path) -> None:
    hub, _, dispatcher, _ = await _hub(tmp_path)
    forwarder = HubForwarder("shared")
    try:
        dispatcher.approval_outcome = ApprovalOutcome.NOT_ALLOWED
        answer = await forwarder.forward_click(f"http://127.0.0.1:{hub.port}", ClickKind.APPROVAL, "a1.tok", "once", "U9", "slack")
        assert answer is ForwardedClick.NOT_ALLOWED
        assert dispatcher.approvals == [("a1.tok", "once", "U9", "slack")]  # the clicker and their gateway
        dispatcher.resolves = True
        assert await forwarder.forward_click(f"http://127.0.0.1:{hub.port}", ClickKind.PENDING, "a1.tok2", "yes", "U9", "") is ForwardedClick.RESOLVED
        assert dispatcher.pending == [("a1.tok2", "yes")]
        dispatcher.resolves = False
        assert await forwarder.forward_click(f"http://127.0.0.1:{hub.port}", ClickKind.PENDING, "a1.tok3", "yes", "U9", "") is ForwardedClick.NOT_MINE
    finally:
        await forwarder.aclose()
        await hub.stop()


async def test_the_internal_routes_refuse_a_stranger_and_an_unknown_agent(tmp_path: Path) -> None:
    hub, sink, _, _ = await _hub(tmp_path)
    wrong = HubForwarder("not-the-secret")
    right = HubForwarder("shared")
    try:
        with pytest.raises(ForwardFailed, match="401"):
            await wrong.forward_turn(f"http://127.0.0.1:{hub.port}", "helper", [_message(tmp_path)])
        assert sink.submitted == []
        with pytest.raises(ForwardFailed, match="404"):
            await right.forward_turn(f"http://127.0.0.1:{hub.port}", "nobody", [_message(tmp_path)])
        async with aiohttp.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{hub.port}{TURNS_PATH}", data="not json",
                              headers={"Authorization": "Bearer shared"}) as r:
                assert r.status == 422
            async with s.post(f"http://127.0.0.1:{hub.port}{CLICKS_PATH}", json={"kind": "WHATEVER", "token": "t"},
                              headers={"Authorization": "Bearer shared"}) as r:
                assert r.status == 422
        with pytest.raises(ForwardFailed):
            await right.forward_turn("http://127.0.0.1:8599", "helper", [_message(tmp_path)])  # nobody listens
    finally:
        await wrong.aclose()
        await right.aclose()
        await hub.stop()
        await asyncio.sleep(0)


async def test_a_forwarded_clicks_kind_is_the_admissions_word_and_goes_by_its_name(tmp_path: Path) -> None:
    """One vocabulary: a kind a replica forwards is the admission's word for
    the click; on the wire it goes by its name, as it always has."""
    assert {k.value for k in ClickKind} == {CLICK_APPROVAL, CLICK_PENDING}
    hub, _, dispatcher, _ = await _hub(tmp_path)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{hub.port}{CLICKS_PATH}", json={"kind": "APPROVAL", "token": "a1.t", "value": "once", "user_id": "U9"},
                              headers={"Authorization": "Bearer shared"}) as r:
                assert r.status == 200 and (await r.json())["outcome"] == "RESOLVED"
            async with s.post(f"http://127.0.0.1:{hub.port}{CLICKS_PATH}", json={"kind": CLICK_APPROVAL, "token": "a1.t"},
                              headers={"Authorization": "Bearer shared"}) as r:
                assert r.status == 422
        assert dispatcher.approvals == [("a1.t", "once", "U9", "")]
    finally:
        await hub.stop()


def test_a_forwarded_clicks_outcomes_are_the_approval_outcomes() -> None:
    """The port may not import the approvals leaf, so the two enums are kept in
    step here: the dispatcher converts one into the other by name."""
    assert {m.name for m in ForwardedClick} == {m.name for m in ApprovalOutcome}


async def test_whether_a_person_may_answer_is_asked_of_the_replica_that_holds_the_question(tmp_path: Path) -> None:
    hub, _, dispatcher, _ = await _hub(tmp_path)
    forwarder = HubForwarder("shared")
    try:
        dispatcher.answerers = {"U9"}
        assert await forwarder.ask_may_answer(f"http://127.0.0.1:{hub.port}", "a1.tok", "U9", "slack") is True
        assert await forwarder.ask_may_answer(f"http://127.0.0.1:{hub.port}", "a1.tok", "U8", "slack") is False
    finally:
        await forwarder.aclose()
        await hub.stop()


async def test_a_forwarded_file_is_saved_under_the_conversation_as_the_owner_keys_it(tmp_path: Path) -> None:
    class _TaskKey:
        def key(self, agent: str, msg) -> str:
            return "task-7"

        def one_persons(self, agent, msg) -> bool:
            return msg.direct

    hub, sink, _, _ = await _hub(tmp_path, keying=_TaskKey())
    forwarder = HubForwarder("shared")
    try:
        assert await forwarder.forward_turn(f"http://127.0.0.1:{hub.port}", "helper", [_message(tmp_path)]) is TurnOutcome.ACTED
        got = sink.submitted[-1]
        store = AttachmentStore(tmp_path / "files", max_bytes=1024)
        assert Path(got.attachments[0].path).parent == store.conversation_dir("helper", "task-7")
    finally:
        await forwarder.aclose()
        await hub.stop()


# -- fields on a confirmation card (K187) -------------------------------------------

_DEPLOY_FORM = Form(title="Deploy", fields=(
    FormField(name="env", label="Environment", type="select", value="prod", choices=(
        Choice("Staging", "stg", "Built-in"), Choice("Production", "prod", "Custom"),
    )),
    FormField(name="note", label="Note", type="text", optional=True),
))


async def test_a_forwarded_change_of_a_cards_fields_changes_them_on_the_owner_and_decides_nothing(tmp_path: Path) -> None:
    hub, _, dispatcher, _ = await _hub(tmp_path)
    forwarder = HubForwarder("shared")
    url = f"http://127.0.0.1:{hub.port}"
    try:
        answer = await forwarder.forward_click(
            url, ClickKind.APPROVAL, "a1.tok", CHANGE_INPUTS_VALUE, "U9", "slack", answers={"env": "prod"},
        )
        assert answer is ForwardedClick.CHANGED
        assert dispatcher.card_answers == [("a1.tok", {"env": "prod"}, "U9", "slack")]
        assert dispatcher.approvals == []  # nothing answered
        dispatcher.card_answers_outcome = ApprovalOutcome.INVALID
        assert await forwarder.forward_click(
            url, ClickKind.APPROVAL, "a1.tok", CHANGE_INPUTS_VALUE, "U9", "slack", answers={"env": "nope"},
        ) is ForwardedClick.INVALID
        dispatcher.card_answers_outcome = ApprovalOutcome.NOT_ALLOWED
        assert await forwarder.forward_click(
            url, ClickKind.APPROVAL, "a1.tok", CHANGE_INPUTS_VALUE, "U8", "slack", answers={"env": "prod"},
        ) is ForwardedClick.NOT_ALLOWED
    finally:
        await forwarder.aclose()
        await hub.stop()


async def test_a_forwarded_answer_carries_the_answers_to_the_cards_fields(tmp_path: Path) -> None:
    hub, _, dispatcher, _ = await _hub(tmp_path)
    forwarder = HubForwarder("shared")
    url = f"http://127.0.0.1:{hub.port}"
    try:
        assert await forwarder.forward_click(
            url, ClickKind.APPROVAL, "a1.tok", "once", "U9", "slack", answers={"env": "stg"},
        ) is ForwardedClick.RESOLVED
        assert dispatcher.approvals == [("a1.tok", "once", "U9", "slack")] and dispatcher.answers == [{"env": "stg"}]
        assert dispatcher.card_answers == []
        dispatcher.approval_outcome = ApprovalOutcome.INVALID
        assert await forwarder.forward_click(
            url, ClickKind.APPROVAL, "a1.tok", "once", "U9", "slack", answers={"env": "nope"},
        ) is ForwardedClick.INVALID
        # Without answers the click carries none; answers that are not an object are refused.
        dispatcher.approval_outcome = ApprovalOutcome.RESOLVED
        assert await forwarder.forward_click(url, ClickKind.APPROVAL, "a1.tok", "once", "U9", "slack") is ForwardedClick.RESOLVED
        assert dispatcher.answers[-1] is None
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{url}{CLICKS_PATH}", json={"kind": "APPROVAL", "token": "a1.tok", "value": "once", "answers": "prod"},
                              headers={"Authorization": "Bearer shared"}) as r:
                assert r.status == 422
        assert len(dispatcher.approvals) == 3
    finally:
        await forwarder.aclose()
        await hub.stop()


async def test_a_cards_fields_are_asked_of_the_replica_that_holds_it(tmp_path: Path) -> None:
    hub, _, dispatcher, _ = await _hub(tmp_path)
    forwarder = HubForwarder("shared")
    url = f"http://127.0.0.1:{hub.port}"
    try:
        assert await forwarder.ask_card_form(url, "a1.tok", "U9", "slack") is None
        dispatcher.opened_card = CardForm("helper", _DEPLOY_FORM)
        assert await forwarder.ask_card_form(url, "a1.tok", "U9", "slack") == CardForm("helper", _DEPLOY_FORM)
        assert dispatcher.card_forms == [("a1.tok", "U9", "slack")] * 2
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{url}{CARD_FORM_PATH}", json={"token": "a1.tok", "user_id": "U9", "gateway": "slack"},
                              headers={"Authorization": "Bearer shared"}) as r:
                body = await r.json()
                assert r.status == 200 and body["agent"] == "helper" and body["form"]["title"] == "Deploy"
            dispatcher.opened_card = None
            async with s.post(f"{url}{CARD_FORM_PATH}", json={"token": "a1.tok", "user_id": "U9", "gateway": "slack"},
                              headers={"Authorization": "Bearer shared"}) as r:
                assert r.status == 200 and await r.json() == {"form": None}
            async with s.post(f"{url}{CARD_FORM_PATH}", json={"token": "a1.tok"},
                              headers={"Authorization": "Bearer not-the-secret"}) as r:
                assert r.status == 401
    finally:
        await forwarder.aclose()
        await hub.stop()
