# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The ws gateway's protocol 2: a service that says hello follows its turns
whole — journal events numbered across turns, deltas it was granted, catch-up
by number, live cards — while a service that says nothing keeps protocol 1
exactly. Real sockets on a port the system picks, the real flow behind."""

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from crucible.approvals import APPROVAL_KEY, ApprovalOutcome
from crucible.flows.agent_flow import AgentFlow
from crucible.flows.coalescer import MessageCoalescer
from crucible.gateways.ws.client import WsChatClient
from crucible.gateways.ws.hub import WsHub
from crucible.ports.admission import ClickNotAdmitted, NotAdmitted
from crucible.ports.agent.events import (
    OUTPUT_TERMINAL,
    TextDelta,
    ThoughtDelta,
    ToolFinished,
    ToolOutput,
    ToolStarted,
)
from crucible.ports.agent.runtime import Deltas
from crucible.ports.chat.types import Action, ApprovalCard, ConversationRef
from crucible.runtimes.pi.profiles import PiProfile
from crucible.runtimes.pi.session import PiResult
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.waiting import wait_until

PROFILE = PiProfile(name="helper", config_dir=Path("agents/helper"), timeout=5.0)
THOUGHT = "SECRET-REASONING-91c2"


class _Streaming:
    """Calls a tool, thinks and writes in pieces when asked, answers."""

    def __init__(self) -> None:
        self.asked: list[Any] = []
        self.cwds: list[Any] = []

    async def run_stateful(self, profile, session_id, message, *, on_event=None, cwd=None, images=(), deltas=None, as_command=False):
        self.asked.append(deltas)
        self.cwds.append(cwd)
        assert on_event is not None
        on_event(ToolStarted(call_id="c1", tool="read", args={}))
        on_event(ToolFinished(call_id="c1", tool="read"))
        if deltas is not None and deltas.thoughts:
            on_event(ThoughtDelta("t1", THOUGHT))
        if deltas is not None and deltas.text:
            on_event(TextDelta("m1", "the "))
            on_event(TextDelta("m1", "answer"))
        return PiResult(text="the answer", tool_calls=["read"])

    async def run_stateless(self, profile, message, *, on_event=None, images=()):
        raise AssertionError("stateful only")

    def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def drop_agent_sessions(self, agent: str) -> int:
        return 0


class _Dispatcher:
    """The clicks a card's controls lead to; refuses who it is told to."""

    def __init__(self, refuse: str = "") -> None:
        self.approvals: list[tuple] = []
        self.answers: list = []  # the card answers each click carried (None for none)
        self.outcome = ApprovalOutcome.RESOLVED
        self._refuse = refuse

    async def resolve_approval(self, token, value, user_id, *, gateway="", origin, answers=None):
        if user_id == self._refuse:
            raise ClickNotAdmitted(NotAdmitted(text="sign in first", code="not_admitted", link="https://x/in"))
        self.approvals.append((token, value, user_id, gateway, origin.channel_id))
        self.answers.append(answers)
        return self.outcome

    async def resolve_pending(self, token, value, *, origin):
        return False

    async def redraw_screen(self, state_raw, value, *, post_id, user_id, origin):
        return None


class _Stack:
    def __init__(self, tmp_path: Path, **hub_kw: Any) -> None:
        self.runtime = _Streaming()
        self.store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
        self.hub = WsHub("127.0.0.1", 0, {"svc": ("tok", None)}, **hub_kw)
        self.chat = WsChatClient(self.hub, "helper")
        self.flow = AgentFlow(self.runtime, PROFILE, self.store, agent_name="helper", followers={"ws": self.chat})
        self.hub.register_agent("helper", MessageCoalescer(self.flow, agent="helper"), self.chat)

    async def __aenter__(self) -> "_Stack":
        await self.hub.start()
        self.session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.session.close()
        await self.hub.stop()
        await self.store.close()

    async def connect(self):
        return await self.session.ws_connect(
            f"http://127.0.0.1:{self.hub.port}/ws", headers={"Authorization": "Bearer tok"},
        )


async def _hello(ws, *features: str) -> dict:
    await ws.send_json({"type": "hello", "protocol": 2, "features": list(features)})
    return await ws.receive_json(timeout=2)


async def _frames_until(ws, done, timeout: float = 3.0) -> list[dict]:
    frames: list[dict] = []
    while not frames or not done(frames[-1]):
        frames.append(await ws.receive_json(timeout=timeout))
    return frames


def _finished(frame: dict) -> bool:
    return frame["type"] == "event" and frame["event"]["type"] == "turn.finished"


def _message(text: str = "hi", conversation: str = "c1", **extra: Any) -> dict:
    return {"type": "message", "agent": "helper", "conversation_id": conversation, "text": text, **extra}


async def _no_frame(ws, wait: float = 0.2) -> None:
    with pytest.raises(asyncio.TimeoutError):
        await ws.receive_json(timeout=wait)


# -- protocol 1, pinned ----------------------------------------------------------


async def test_protocol_1_is_what_a_service_without_hello_gets(tmp_path: Path) -> None:
    async with _Stack(tmp_path, deltas={"svc": Deltas(text=True, thoughts=True)}) as stack:
        ws = await stack.connect()
        await ws.send_json(_message())
        frame = await ws.receive_json(timeout=3)
        assert frame == {"type": "reply", "agent": "helper", "conversation_id": "c1", "text": "the answer"}
        await _no_frame(ws)  # no event, no delta: nothing of protocol 2
        assert stack.runtime.asked == [Deltas()]
        # A card degrades to its text: nobody can answer it here.
        ref = ConversationRef(channel_id="svc:c1", conversation_id="svc:c1", message_id="m")
        post_id = await stack.chat.post_confirmation(
            ref, ApprovalCard(agent="helper", headline="May I?"), [Action(id="a", label="Yes", value="yes")],
            callback_url="",
        )
        assert post_id == ""
        frame = await ws.receive_json(timeout=2)
        assert frame["type"] == "notice" and "May I?" in frame["text"] and "code" not in frame
        await ws.close()
        # Offline: the 200-frame buffer, flushed on reconnect, oldest dropped.
        await wait_until(lambda: "svc" not in stack.hub._conns)  # noqa: SLF001 - the hub saw it go
        for n in range(201):
            await stack.chat.post_reply(ref, f"r{n}")
        ws = await stack.connect()
        first = await ws.receive_json(timeout=2)
        assert first == {"type": "reply", "agent": "helper", "conversation_id": "c1", "text": "r1"}
        rest = [await ws.receive_json(timeout=2) for _ in range(199)]
        assert rest[-1]["text"] == "r200"
        await ws.close()


async def test_a_connection_that_does_not_open_with_hello_speaks_protocol_1(tmp_path: Path) -> None:
    async with _Stack(tmp_path) as stack:
        ws = await stack.connect()
        assert (await _hello(ws, "turns"))["features"] == ["turns"]
        await ws.close()
        ws = await stack.connect()
        await ws.send_json(_message())
        assert (await ws.receive_json(timeout=3))["type"] == "reply"
        await ws.close()


# -- hello ------------------------------------------------------------------------


async def test_hello_grants_deltas_only_beside_turns_and_as_far_as_allowed(tmp_path: Path) -> None:
    async with _Stack(tmp_path, deltas={"svc": Deltas(text=True)}) as stack:
        ws = await stack.connect()
        answer = await _hello(ws, "turns", "deltas.text", "deltas.thoughts", "unknown")
        assert answer["type"] == "hello" and answer["protocol"] == 2
        assert answer["features"] == ["turns", "deltas.text"]
        assert answer["agents"] == [{"name": "helper", "role": "", "description": ""}]
        assert (await _hello(ws, "deltas.text"))["features"] == []  # no turns, no deltas
        await ws.send_json({"type": "hello", "protocol": 3, "features": []})
        refused = await ws.receive_json(timeout=2)
        assert refused["type"] == "error" and refused["code"] == "protocol"
        await ws.close()


async def test_no_delta_is_granted_without_the_operators_say(tmp_path: Path) -> None:
    async with _Stack(tmp_path) as stack:
        ws = await stack.connect()
        assert (await _hello(ws, "turns", "deltas.text", "deltas.thoughts"))["features"] == ["turns"]
        await ws.send_json(_message())
        frames = await _frames_until(ws, _finished)
        assert not [f for f in frames if f["type"] == "delta"]
        assert stack.runtime.asked == [Deltas()]
        await ws.close()


# -- a followed turn -------------------------------------------------------------


async def test_a_followed_turn_arrives_as_events_and_the_granted_deltas(tmp_path: Path) -> None:
    async with _Stack(tmp_path, deltas={"svc": Deltas(text=True)}) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns", "deltas.text", "deltas.thoughts")
        await ws.send_json(_message())
        frames = await _frames_until(ws, _finished)
        kinds = [f["event"]["type"] if f["type"] == "event" else f"delta:{f['kind']}" for f in frames]
        assert kinds == [
            "turn.started", "tool.started", "tool.finished", "delta:text", "delta:text", "message", "turn.finished",
        ]
        events = [f for f in frames if f["type"] == "event"]
        assert [f["seq"] for f in events] == [1, 2, 3, 4, 5]
        assert [f["event"]["seq"] for f in events] == [1, 2, 3, 4, 5]
        turn_id = events[0]["turn_id"]
        assert turn_id and all(f["turn_id"] == turn_id and f["conversation_id"] == "c1" for f in frames)
        assert all(f["agent"] == "helper" for f in frames)
        deltas = [f for f in frames if f["type"] == "delta"]
        assert deltas[0] == {
            "type": "delta", "agent": "helper", "conversation_id": "c1", "turn_id": turn_id,
            "message_id": "m1", "kind": "text", "text": "the ",
        }
        assert "seq" not in deltas[0]
        assert events[0]["event"]["startedBy"] == "caller"
        assert events[3]["event"]["text"] == "the answer" and events[3]["event"]["format"] == "markdown"
        finished = events[-1]["event"]
        assert finished["outcome"] == "replied" and finished["calls"] == 1 and finished["failedCalls"] == 0
        assert stack.runtime.asked == [Deltas(text=True)]
        # The journal holds the events, never a delta and never the reasoning.
        journal = stack.hub.turns.journal("svc:c1")
        assert journal is not None and [e.type for e in journal.since(0)] == kinds[:3] + kinds[5:]
        assert THOUGHT not in repr(journal.since(0))
        # A second turn goes on numbering.
        await ws.send_json(_message("again", message_id="x2"))
        second = [f for f in await _frames_until(ws, _finished) if f["type"] == "event"]
        assert second[0]["seq"] == 6 and second[0]["turn_id"] != turn_id
        await ws.close()


async def test_thoughts_arrive_only_where_allowed_and_asked(tmp_path: Path) -> None:
    async with _Stack(tmp_path, deltas={"svc": Deltas(text=True, thoughts=True)}) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns", "deltas.thoughts")
        await ws.send_json(_message())
        frames = await _frames_until(ws, _finished)
        deltas = [f for f in frames if f["type"] == "delta"]
        assert [(d["kind"], d["text"]) for d in deltas] == [("thought", THOUGHT)]
        assert THOUGHT not in repr(stack.hub.turns.journal("svc:c1").since(0))  # type: ignore[union-attr]
        await ws.close()


# -- catching up -----------------------------------------------------------------


async def test_subscribe_replays_what_came_after_and_says_when_some_is_gone(tmp_path: Path) -> None:
    async with _Stack(tmp_path, events_kept=3) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns")
        await ws.send_json(_message())
        await _frames_until(ws, _finished)  # 5 events: 3 kept
        await ws.close()
        ws = await stack.connect()
        await _hello(ws, "turns")
        await ws.send_json({"type": "subscribe", "conversation_id": "c1", "after": 3})
        replayed = [await ws.receive_json(timeout=2) for _ in range(2)]
        assert [f["seq"] for f in replayed] == [4, 5]
        await _no_frame(ws)
        await ws.send_json({"type": "subscribe", "conversation_id": "c1", "after": 0})
        gap = await ws.receive_json(timeout=2)
        assert gap == {"type": "gap", "conversation_id": "c1", "oldest": 3}
        assert [(await ws.receive_json(timeout=2))["seq"] for _ in range(3)] == [3, 4, 5]
        # A number from beyond what the journal reached: it began again.
        await ws.send_json({"type": "subscribe", "conversation_id": "c1", "after": 99})
        assert (await ws.receive_json(timeout=2))["type"] == "gap"
        await ws.close()


async def test_events_go_on_into_the_journal_while_the_service_is_away(tmp_path: Path) -> None:
    async with _Stack(tmp_path) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns")
        await ws.close()
        await wait_until(lambda: "svc" not in stack.hub._conns)  # noqa: SLF001 - the hub saw it go
        ref = ConversationRef(channel_id="svc:c9", conversation_id="svc:c9", message_id="m")
        await stack.chat.post_notice(ref, "while you were away", code="task")
        ws = await stack.connect()
        await _no_frame(ws)  # no protocol-1 buffer to flush
        await _hello(ws, "turns")
        await ws.send_json({"type": "subscribe", "conversation_id": "c9", "after": 0})
        frame = await ws.receive_json(timeout=2)
        assert frame["event"]["type"] == "notice" and frame["event"]["code"] == "task"
        assert frame["turn_id"] == "" and frame["seq"] == 1
        await ws.close()


async def test_subscribe_and_action_need_a_hello_granted_turns(tmp_path: Path) -> None:
    async with _Stack(tmp_path) as stack:
        ws = await stack.connect()
        await ws.send_json({"type": "subscribe", "conversation_id": "c1", "after": 0})
        assert (await ws.receive_json(timeout=2))["code"] == "protocol"
        await ws.send_json({"type": "action", "conversation_id": "c1", "post_id": "p", "action_id": "a"})
        assert (await ws.receive_json(timeout=2))["code"] == "protocol"
        await ws.close()


# -- cards -------------------------------------------------------------------------


async def _card_up(stack: _Stack, ws) -> tuple[str, dict]:
    ref = ConversationRef(channel_id="svc:c1", conversation_id="svc:c1", message_id="m")
    post_id = await stack.chat.post_confirmation(
        ref, ApprovalCard(agent="helper", headline="May I write?"),
        [Action(id="yes", label="Yes", value="approve", context={APPROVAL_KEY: "tok-1"})], callback_url="",
    )
    frame = await ws.receive_json(timeout=2)
    return post_id, frame


async def test_a_confirmation_is_an_event_answered_by_an_action_frame(tmp_path: Path) -> None:
    dispatcher = _Dispatcher()
    async with _Stack(tmp_path, dispatcher=dispatcher) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns")
        post_id, frame = await _card_up(stack, ws)
        assert post_id and frame["event"]["type"] == "confirmation" and frame["event"]["postId"] == post_id
        assert frame["event"]["headline"] == "May I write?" and frame["event"]["actions"][0]["id"] == "yes"
        await ws.send_json({
            "type": "action", "conversation_id": "c1", "post_id": post_id, "action_id": "yes",
            "value": "ignored for a button", "user_id": "u7",
        })
        answer = await ws.receive_json(timeout=2)
        assert answer == {"type": "outcome", "conversation_id": "c1", "post_id": post_id, "outcome": "resolved"}
        assert dispatcher.approvals == [("tok-1", "approve", "u7", "ws", "svc:c1")]
        # The verdict rewrites the card, with nothing left to click.
        await stack.chat.update_confirmation(post_id, ApprovalCard(agent="helper", headline="Done", verdict="approved"))
        updated = await ws.receive_json(timeout=2)
        assert updated["event"]["type"] == "confirmation.updated" and updated["event"]["actions"] == []
        await ws.send_json({"type": "action", "conversation_id": "c1", "post_id": "nope", "action_id": "yes"})
        assert (await ws.receive_json(timeout=2))["code"] == "not_found"
        await ws.close()


async def test_a_click_not_admitted_is_an_error_and_the_card_stays_live(tmp_path: Path) -> None:
    dispatcher = _Dispatcher(refuse="stranger")
    async with _Stack(tmp_path, dispatcher=dispatcher) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns")
        post_id, _ = await _card_up(stack, ws)
        click = {"type": "action", "conversation_id": "c1", "post_id": post_id, "action_id": "yes"}
        await ws.send_json({**click, "user_id": "stranger"})
        refused = await ws.receive_json(timeout=2)
        assert refused["type"] == "error" and refused["code"] == "not_admitted"
        assert refused["link"] == "https://x/in" and refused["post_id"] == post_id
        await ws.send_json({**click, "user_id": "u7"})
        assert (await ws.receive_json(timeout=2))["outcome"] == "resolved"
        await ws.close()


async def test_a_cards_fields_are_answered_with_the_action_frame(tmp_path: Path) -> None:
    """``answers`` in an action answer the card's fields with the click; what is
    not an object, or answers the fields do not take, are an error frame and
    the card stays live."""
    dispatcher = _Dispatcher()
    async with _Stack(tmp_path, dispatcher=dispatcher) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns")
        post_id, _ = await _card_up(stack, ws)
        click = {"type": "action", "conversation_id": "c1", "post_id": post_id, "action_id": "yes", "user_id": "u7"}
        await ws.send_json({**click, "answers": "prod"})
        refused = await ws.receive_json(timeout=2)
        assert refused["type"] == "error" and refused["code"] == "validation" and dispatcher.approvals == []
        dispatcher.outcome = ApprovalOutcome.INVALID
        await ws.send_json({**click, "answers": {"env": "nope"}})
        refused = await ws.receive_json(timeout=2)
        assert refused["type"] == "error" and refused["code"] == "validation"
        await _no_frame(ws, 0.1)  # nothing retired
        dispatcher.outcome = ApprovalOutcome.RESOLVED
        await ws.send_json({**click, "answers": {"env": "prod"}})
        assert (await ws.receive_json(timeout=2))["outcome"] == "resolved"
        assert dispatcher.answers == [{"env": "nope"}, {"env": "prod"}]
        assert dispatcher.approvals[-1] == ("tok-1", "approve", "u7", "ws", "svc:c1")
        await ws.send_json(click)
        assert (await ws.receive_json(timeout=2))["outcome"] == "resolved" and dispatcher.answers[-1] is None
        await ws.close()


class _NotesThenRefuses(_Dispatcher):
    """Says something in the conversation, then refuses the click: what was
    said first must be read first."""

    def __init__(self, stack_ref: list) -> None:
        super().__init__()
        self._stack_ref = stack_ref

    async def resolve_approval(self, token, value, user_id, *, gateway="", origin, answers=None):
        self._stack_ref[0].hub.emit("helper", "svc:c1", "notice", code="note", text="said before the refusal")
        raise ClickNotAdmitted(NotAdmitted(text="sign in first", code="not_admitted"))


async def test_a_refusal_arrives_after_what_was_written_before_it(tmp_path: Path) -> None:
    stack_ref: list = []
    async with _Stack(tmp_path, dispatcher=_NotesThenRefuses(stack_ref)) as stack:
        stack_ref.append(stack)
        ws = await stack.connect()
        await _hello(ws, "turns")
        post_id, _ = await _card_up(stack, ws)
        await ws.send_json({"type": "action", "conversation_id": "c1", "post_id": post_id, "action_id": "yes"})
        first, second = await ws.receive_json(timeout=2), await ws.receive_json(timeout=2)
        assert (first["type"], first["event"]["code"]) == ("event", "note")
        assert (second["type"], second["code"]) == ("error", "not_admitted")
        # A bad frame's refusal waits its turn behind what was queued too.
        stack.hub.emit("helper", "svc:c1", "notice", code="queued", text="x")
        await ws.send_str("not json")
        assert (await ws.receive_json(timeout=2))["event"]["code"] == "queued"
        assert (await ws.receive_json(timeout=2))["type"] == "error"
        await ws.close()


def _followed(stack: _Stack, deltas: Deltas):
    from crucible.ports.chat.types import IncomingMessage

    msg = IncomingMessage(
        ref=ConversationRef(channel_id="svc:c1", conversation_id="svc:c1", message_id="m"), text="x",
        user_id="u", username="u", kind="dm",
    )
    followed = stack.hub.follow("helper", msg, "t1")
    assert followed is not None and followed.deltas == deltas
    return followed


def _text_delta(text: str) -> TextDelta:
    return TextDelta("m1", text)


def _terminal_output(text: str) -> ToolOutput:
    return ToolOutput(call_id="c1", tool="bash", form=OUTPUT_TERMINAL, text=text)


@pytest.mark.parametrize(
    ("deltas", "capability", "frame_type", "piece"),
    [
        (Deltas(text=True), "deltas.text", "delta", _text_delta),
        (Deltas(tool_output=True), "tool_output", "tool_output", _terminal_output),
    ],
    ids=["deltas", "tool_output"],
)
async def test_a_slow_reader_loses_deltas_and_tool_output_first_and_is_closed_rather_than_lose_an_event(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
    deltas: Deltas, capability: str, frame_type: str, piece: Callable[[str], Any],
) -> None:
    caplog.set_level("INFO", logger="crucible.gateways.ws.hub")
    async with asyncio.timeout(10), _Stack(tmp_path, deltas={"svc": deltas}, outbox_frames=3) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns", capability)
        followed = _followed(stack, deltas)  # turn.started: 1 of 3
        # Nothing yields to the writer in between: the outbox fills.
        for n in range(5):
            followed.on_event(piece(f"o{n}"))
        assert caplog.text.count("deltas and tool output are dropped") == 1
        frames = [await ws.receive_json(timeout=2) for _ in range(3)]
        assert [f["type"] for f in frames] == ["event", frame_type, frame_type]
        assert [f["text"] for f in frames[1:]] == ["o0", "o1"]
        # Room again: the next piece goes.
        followed.on_event(piece("later"))
        assert (await ws.receive_json(timeout=2))["text"] == "later"
        # An event that finds no room closes the connection; it is in the journal.
        for n in range(3):
            followed.on_event(piece(f"e{n}"))
        stack.hub.emit("helper", "svc:c1", "notice", code="kept", text="in the journal")
        received = []
        while (msg := await ws.receive(timeout=2)).type == aiohttp.WSMsgType.TEXT:
            received.append(msg.json())
        assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING)
        assert ws.close_code == aiohttp.WSCloseCode.TRY_AGAIN_LATER
        assert "kept" not in repr(received) and "closing the connection" in caplog.text
        ws = await stack.connect()
        await _hello(ws, "turns")
        await ws.send_json({"type": "subscribe", "conversation_id": "c1", "after": 1})
        assert (await ws.receive_json(timeout=2))["event"]["code"] == "kept"
        await ws.close()


async def test_a_card_answered_with_interactivity_off_is_not_available(tmp_path: Path) -> None:
    async with _Stack(tmp_path) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns")
        await ws.send_json({"type": "action", "conversation_id": "c1", "post_id": "p", "action_id": "a"})
        refused = await ws.receive_json(timeout=2)
        assert refused["type"] == "error" and refused["code"] == "not_available"
        await ws.close()


async def test_a_retracted_card_is_retired_in_the_journal(tmp_path: Path) -> None:
    async with _Stack(tmp_path, dispatcher=_Dispatcher()) as stack:
        ws = await stack.connect()
        await _hello(ws, "turns")
        post_id, _ = await _card_up(stack, ws)
        await stack.chat.retract(post_id, "withdrawn")
        frame = await ws.receive_json(timeout=2)
        assert frame["event"] == {**frame["event"], "type": "actions.retired", "postId": post_id, "text": "withdrawn"}
        await ws.send_json({"type": "action", "conversation_id": "c1", "post_id": post_id, "action_id": "yes"})
        assert (await ws.receive_json(timeout=2))["code"] == "not_found"
        await ws.close()


# -- the working folder (K174) -----------------------------------------------------


async def test_a_folder_is_taken_only_within_the_services_roots(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    (root / "app").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", root / "out")
    async with _Stack(tmp_path, roots={"svc": (str(root),)}) as stack:
        ws = await stack.connect()
        for cwd, code in (
            (str(tmp_path / "elsewhere"), "cwd_refused"), (str(root / "out"), "cwd_refused"),
            (str(root / "missing"), "cwd_refused"), ("projects/app", "cwd_refused"),
        ):
            await ws.send_json(_message(cwd=cwd))
            frame = await ws.receive_json(timeout=2)
            assert frame["type"] == "error" and frame["code"] == code, cwd
        await ws.send_json(_message(cwd=str(root / "app" / ".." / "app")))
        assert (await ws.receive_json(timeout=3))["type"] == "reply"
        # A later message naming none keeps the conversation's folder.
        await ws.send_json(_message("again", message_id="x2"))
        assert (await ws.receive_json(timeout=3))["type"] == "reply"
        assert stack.runtime.cwds == [str((root / "app").resolve())] * 2
        await ws.close()


async def test_a_service_without_roots_may_name_no_folder(tmp_path: Path) -> None:
    async with _Stack(tmp_path) as stack:
        ws = await stack.connect()
        await ws.send_json(_message(cwd=str(tmp_path)))
        frame = await ws.receive_json(timeout=2)
        assert frame["type"] == "error" and frame["code"] == "cwd_not_allowed"
        await ws.send_json(_message())
        assert (await ws.receive_json(timeout=3))["type"] == "reply"
        assert stack.runtime.cwds == [None]
        await ws.close()


async def test_the_hub_says_the_port_it_was_given(tmp_path: Path) -> None:
    hub = WsHub("127.0.0.1", 0, {})
    assert hub.port == 0
    await hub.start()
    try:
        assert hub.port > 0
    finally:
        await hub.stop()


def test_a_followed_turn_sends_only_the_kinds_it_was_granted() -> None:
    from crucible.gateways.ws.turns import WsTurns
    from crucible.ports.chat.types import IncomingMessage

    sent: list[dict] = []
    turns = WsTurns(lambda conversation, frame: sent.append(frame))
    msg = IncomingMessage(
        ref=ConversationRef(channel_id="svc:c1", conversation_id="svc:c1", message_id="m"), text="x",
        user_id="u", username="u", kind="dm",
    )
    followed = turns.follow("helper", msg, "t1", Deltas(text=True), lambda conversation, frame: sent.append(frame))
    followed.on_event(ThoughtDelta("m1", THOUGHT))
    followed.on_event(TextDelta("m2", "piece"))
    assert [(f["type"], f.get("kind")) for f in sent] == [("event", None), ("delta", "text")]
    assert THOUGHT not in repr(sent)


async def test_what_is_said_after_a_turn_ended_belongs_to_no_turn() -> None:
    from crucible.gateways.ws.turns import WsTurns
    from crucible.ports.chat.flow import TurnOutcome
    from crucible.ports.chat.types import IncomingMessage

    sent: list[dict] = []
    turns = WsTurns(lambda conversation, frame: sent.append(frame))
    msg = IncomingMessage(
        ref=ConversationRef(channel_id="svc:c1", conversation_id="svc:c1", message_id="m"), text="x",
        user_id="u", username="u", kind="dm",
    )
    followed = turns.follow("helper", msg, "t1", Deltas(), lambda conversation, frame: None)
    turns.emit("helper", "svc:c1", "message", text="inside")
    await followed.end(TurnOutcome.REPLIED)
    turns.emit("helper", "svc:c1", "notice", text="after")
    assert [(f["event"]["type"], f["turn_id"]) for f in sent] == [
        ("turn.started", "t1"), ("message", "t1"), ("turn.finished", "t1"), ("notice", ""),
    ]
