# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Deltas: the text as the model writes it and its reasoning, out only when a
turn asked — from both drivers, through the flow to the one client that
follows the turn, and to nothing else (the trace, the telemetry, the chat)."""

import asyncio
import dataclasses
from pathlib import Path
from typing import Any

import pytest

from crucible.flows.agent_flow import AgentFlow
from crucible.flows.tracers import TracerByGateway
from crucible.gateways.http.turns import HttpTurns
from crucible.ports.agent.events import (
    TextDelta,
    TextProgress,
    ThoughtDelta,
    ToolFinished,
    ToolStarted,
)
from crucible.ports.agent.runtime import NO_DELTAS, Deltas
from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.chat.gateway import GATEWAY_HTTP
from crucible.ports.chat.types import KIND_DM, ConversationRef, IncomingMessage
from crucible.ports.telemetry import CONTENT_TEXT
from crucible.runtimes.acp.adapters.claude import ClaudeAdapter
from crucible.runtimes.acp.events import PromptTurn
from crucible.runtimes.common.limits import TurnLimits
from crucible.runtimes.pi.profiles import PiProfile
from crucible.runtimes.pi.session import PiResult, PiRpcSession
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.chat import FakeChat
from tests.fakes.fake_transport import FakeTransport

PROFILE = PiProfile(name="assistant", config_dir=Path("agents/assistant"), timeout=5.0)
THOUGHT = "SECRET-REASONING-7f3a"  # what must reach no sink but the follower


def _dm(text: str = "hello", *, gateway: str = "") -> IncomingMessage:
    return IncomingMessage(
        ref=ConversationRef(channel_id="dm1", conversation_id="dm1", message_id="p1", thread_root_id=""),
        text=text, user_id="u1", username="roman", kind=KIND_DM, is_dm=True, gateway=gateway,
    )


def test_a_stretch_keeps_one_id_until_it_ends_and_nothing_unasked_is_made() -> None:
    from crucible.runtimes.common.deltas import DeltaStretches

    stretches = DeltaStretches(Deltas(text=True))
    first, second = stretches.text("a"), stretches.text("b")
    assert first is not None and second is not None and first.message_id == second.message_id
    assert stretches.thought("thinking") is None and stretches.text("") is None
    stretches.end()
    third = stretches.text("c")
    assert third is not None and third.message_id != first.message_id
    assert DeltaStretches().text("x") is None


def test_deltas_ask_for_something_only_when_a_flag_is_set() -> None:
    assert not NO_DELTAS and not Deltas()
    assert Deltas(text=True) and Deltas(thoughts=True)


# -- the drivers ----------------------------------------------------------------


async def _acp_turn(deltas: Deltas) -> tuple[list[Any], Any]:
    events: list[Any] = []
    turn = PromptTurn(ClaudeAdapter(), events.append, deltas=deltas)
    await turn.take({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": THOUGHT}})
    await turn.take({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Let me "}})
    await turn.take({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "check."}})
    await turn.take({"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "engine: whoami", "rawInput": {}})
    await turn.take({"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"})
    await turn.take({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "It is you."}})
    return events, turn.finish({"stopReason": "end_turn"})


async def test_acp_sends_no_delta_unless_the_turn_asked() -> None:
    events, result = await _acp_turn(NO_DELTAS)
    assert not [e for e in events if isinstance(e, (TextDelta, ThoughtDelta))]
    assert result.text == "It is you."


async def test_acp_sends_a_delta_per_chunk_with_a_new_stretch_after_a_call() -> None:
    events, result = await _acp_turn(Deltas(text=True))
    texts = [e for e in events if isinstance(e, TextDelta)]
    assert [d.text for d in texts] == ["Let me ", "check.", "It is you."]
    assert texts[0].message_id == texts[1].message_id != texts[2].message_id
    assert not [e for e in events if isinstance(e, ThoughtDelta)]  # text asked, thoughts not
    # The finished text travels as it always has.
    assert [e.text for e in events if isinstance(e, TextProgress)] == ["Let me check."]
    assert result.text == "It is you."


async def test_acp_sends_thoughts_only_when_asked() -> None:
    events, _ = await _acp_turn(Deltas(thoughts=True))
    assert [e.text for e in events if isinstance(e, ThoughtDelta)] == [THOUGHT]
    assert not [e for e in events if isinstance(e, TextDelta)]


def _pi_reactor(transport: FakeTransport):
    def react(command: dict) -> None:
        if command.get("type") != "prompt":
            return
        update = lambda kind, **rest: transport.emit(  # noqa: E731
            {"type": "message_update", "assistantMessageEvent": {"type": kind, **rest}})
        transport.emit({"type": "agent_start"})
        transport.emit({"type": "turn_start"})
        update("thinking_delta", contentIndex=0, delta=THOUGHT)
        update("text_delta", contentIndex=1, delta="Look")
        update("text_delta", contentIndex=1, delta="ing.")
        update("text_end", contentIndex=1, content="Looking.")
        transport.emit({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "read", "args": {}})
        transport.emit({"type": "tool_execution_end", "toolCallId": "c1", "toolName": "read", "isError": False})
        transport.emit({"type": "turn_start"})
        update("text_delta", contentIndex=0, delta="Done.")
        update("text_end", contentIndex=0, content="Done.")
        transport.emit({"type": "agent_end", "messages": []})
        transport.emit({"type": "agent_settled", "aborted": False})

    return react


async def _pi_turn(deltas: Deltas) -> tuple[list[Any], PiResult]:
    transport = FakeTransport()
    transport._reactor = _pi_reactor(transport)
    session = PiRpcSession(transport)
    session.start()
    events: list[Any] = []
    result = await asyncio.wait_for(
        session.prompt("hi", limits=TurnLimits(timeout=2.0), on_event=events.append, deltas=deltas), 5,
    )
    await session.close()
    return events, result


async def test_pi_sends_no_delta_unless_the_turn_asked() -> None:
    events, result = await _pi_turn(NO_DELTAS)
    assert not [e for e in events if isinstance(e, (TextDelta, ThoughtDelta))]
    assert result.text == "Done."


async def test_pi_maps_text_and_thinking_deltas_with_a_new_stretch_after_a_call() -> None:
    events, result = await _pi_turn(Deltas(text=True, thoughts=True))
    texts = [e for e in events if isinstance(e, TextDelta)]
    assert [d.text for d in texts] == ["Look", "ing.", "Done."]
    assert texts[0].message_id == texts[1].message_id != texts[2].message_id
    assert [e.text for e in events if isinstance(e, ThoughtDelta)] == [THOUGHT]
    assert result.text == "Done."


async def test_pi_sends_only_the_kind_asked() -> None:
    events, _ = await _pi_turn(Deltas(text=True))
    assert not [e for e in events if isinstance(e, ThoughtDelta)]
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["Look", "ing.", "Done."]


# -- the flow: asked only for a follower, handed only to it ---------------------


class _Streaming:
    """A runtime that writes a thought and its answer in pieces when asked —
    and says what it was asked."""

    def __init__(self) -> None:
        self.asked: list[Deltas | None] = []

    async def run_stateful(self, profile, session_id, message, *, on_event=None, cwd=None, images=(), deltas=None, as_command=False):
        self.asked.append(deltas)
        assert on_event is not None
        on_event(ToolStarted(call_id="c1", tool="read", args={}))
        on_event(ToolFinished(call_id="c1", tool="read"))
        if deltas is not None and deltas.thoughts:
            on_event(ThoughtDelta("m1", THOUGHT))
        if deltas is not None and deltas.text:
            on_event(TextDelta("m2", "the "))
            on_event(TextDelta("m2", "answer"))
        return PiResult(text="the answer", tool_calls=["read"])

    async def run_stateless(self, profile, message, *, on_event=None, images=()):
        raise AssertionError("stateful only")

    def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def drop_agent_sessions(self, agent: str) -> int:
        return 0


class _Followed:
    def __init__(self, deltas: Deltas) -> None:
        self._deltas = deltas
        self.events: list[Any] = []
        self.ended: list[TurnOutcome] = []

    @property
    def deltas(self) -> Deltas:
        return self._deltas

    def on_event(self, event) -> None:
        self.events.append(event)

    async def end(self, outcome: TurnOutcome) -> None:
        self.ended.append(outcome)


class _Follower:
    """Follows the turns of the gateway it is named for (``TurnFollower``)."""

    def __init__(self, deltas: Deltas) -> None:
        self.followed = _Followed(deltas)
        self.turn_ids: list[str] = []

    def follow(self, msg, turn_id):
        self.turn_ids.append(turn_id)
        return self.followed


class _Recorder:
    """Every sink but the follower: a tracer, the telemetry."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    def record(self, event) -> None:  # Telemetry
        self.events.append(event)

    def begin(self, record, chat, *, anchor=None, gateway=""):  # TurnTracer
        return self

    def on_event(self, event) -> None:  # ActiveTrace
        self.events.append(event)

    async def end(self, *, interrupted: bool = False) -> None:
        return None


def _flow(tmp_path: Path, runtime, **kw) -> AgentFlow:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    return AgentFlow(runtime, PROFILE, store, agent_name="assistant", **kw)


async def test_a_chat_nobody_follows_asks_for_no_delta(tmp_path: Path) -> None:
    runtime = _Streaming()
    chat = FakeChat()
    await asyncio.wait_for(_flow(tmp_path, runtime).handle(_dm(), chat), 5)
    assert runtime.asked == [NO_DELTAS]
    assert chat.replies[0][1] == "the answer"


async def test_the_follower_is_picked_by_the_gateway_not_by_the_chat_client(tmp_path: Path) -> None:
    class _ChatThatFollows(FakeChat, _Follower):
        def __init__(self) -> None:
            FakeChat.__init__(self)
            _Follower.__init__(self, Deltas(text=True))

    runtime = _Streaming()
    follower, chat = _Follower(Deltas(text=True)), _ChatThatFollows()
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    flow = AgentFlow(runtime, PROFILE, store, agent_name="assistant", followers={"ws": follower})
    try:
        # A turn through another gateway: nobody follows it, whatever the client can do.
        await asyncio.wait_for(flow.handle(_dm(), chat), 5)
        assert follower.turn_ids == [] and chat.turn_ids == [] and runtime.asked == [NO_DELTAS]
        # Through the gateway named: its follower, and the client is still not asked.
        through_ws = dataclasses.replace(_dm(gateway="ws"), ref=ConversationRef(
            channel_id="dm2", conversation_id="dm2", message_id="p2", thread_root_id="",
        ))
        await asyncio.wait_for(flow.handle(through_ws, chat), 5)
        assert len(follower.turn_ids) == 1 and chat.turn_ids == [] and runtime.asked[-1] == Deltas(text=True)
    finally:
        await store.close()


async def test_the_follower_alone_gets_the_deltas_it_asked_for(tmp_path: Path) -> None:
    runtime = _Streaming()
    follower, chat = _Follower(Deltas(text=True, thoughts=True)), FakeChat()
    tracer, telemetry = _Recorder(), _Recorder()
    flow = _flow(tmp_path, runtime, tracer=TracerByGateway({}, default=tracer), followers={"ws": follower},
                 telemetry=telemetry, telemetry_content=CONTENT_TEXT)

    outcome = await asyncio.wait_for(flow.handle(_dm(gateway="ws"), chat), 5)

    assert runtime.asked == [Deltas(text=True, thoughts=True)]
    followed = follower.followed
    assert [type(e).__name__ for e in followed.events] == [
        "ToolStarted", "ToolFinished", "ThoughtDelta", "TextDelta", "TextDelta",
    ]
    assert followed.ended == [outcome] == [TurnOutcome.REPLIED]
    assert len(follower.turn_ids) == 1 and follower.turn_ids[0]
    # The fences: the trace and the telemetry got the tool activity and the
    # turn, never a delta and never the reasoning; the chat got the answer.
    for sink in (tracer.events, telemetry.events):
        assert not [e for e in sink if isinstance(e, (TextDelta, ThoughtDelta))]
        assert THOUGHT not in repr(sink)
    assert [type(e).__name__ for e in tracer.events] == ["ToolStarted", "ToolFinished"]
    assert THOUGHT not in repr(chat.replies) + repr(chat.notices)


async def test_a_follower_that_asked_for_nothing_gets_no_delta(tmp_path: Path) -> None:
    runtime = _Streaming()
    follower, chat = _Follower(NO_DELTAS), FakeChat()
    await asyncio.wait_for(_flow(tmp_path, runtime, followers={"ws": follower}).handle(_dm(gateway="ws"), chat), 5)
    assert runtime.asked == [NO_DELTAS]
    assert not [e for e in follower.followed.events if isinstance(e, (TextDelta, ThoughtDelta))]
    assert follower.followed.ended == [TurnOutcome.REPLIED]


async def test_the_http_journal_never_sees_a_delta(tmp_path: Path) -> None:
    """An http turn asks for none; and a delta that came anyway is kept off its trace."""
    turns = HttpTurns()
    turn, _ = turns.start(agent="assistant", conversation="dm1", owner="r/u1", client_message_id="m1")
    runtime = _Streaming()
    flow = _flow(tmp_path, runtime, tracer=TracerByGateway({GATEWAY_HTTP: turns}))
    await asyncio.wait_for(flow.handle(_dm(gateway=GATEWAY_HTTP), FakeChat()), 5)
    assert runtime.asked == [NO_DELTAS]
    trace = turns.begin(type("R", (), {"conversation_id": "dm1", "runtime_session_id": "s"})(), FakeChat())
    trace.on_event(TextDelta("m", "piece"))
    trace.on_event(ThoughtDelta("m", THOUGHT))
    assert [e.type for e in turn.journal.since(0)] == ["turn.started", "tool.started", "tool.finished"]
    assert THOUGHT not in repr(turn.journal.since(0))


async def test_the_follower_is_told_how_a_turn_not_admitted_ended(tmp_path: Path) -> None:
    from crucible.ports.admission import NotAdmitted

    class _No:
        async def admit(self, agent, msg):
            return NotAdmitted(code="budget", text="over budget")

    runtime = _Streaming()
    follower, chat = _Follower(Deltas(text=True)), FakeChat()
    outcome = await asyncio.wait_for(_flow(tmp_path, runtime, admission=_No(), followers={"ws": follower}).handle(
        _dm(gateway="ws"), chat,
    ), 5)
    assert outcome is TurnOutcome.NOT_ADMITTED
    assert follower.followed.ended == [TurnOutcome.NOT_ADMITTED] and runtime.asked == []


async def test_a_follower_that_breaks_at_the_end_costs_the_turn_nothing(tmp_path: Path) -> None:
    class _Broken(_Followed):
        async def end(self, outcome):
            raise RuntimeError("gone")

    follower, chat = _Follower(NO_DELTAS), FakeChat()
    follower.followed = _Broken(NO_DELTAS)
    flow = _flow(tmp_path, _Streaming(), followers={"ws": follower})
    outcome = await asyncio.wait_for(flow.handle(_dm(gateway="ws"), chat), 5)
    assert outcome is TurnOutcome.REPLIED and chat.replies


@pytest.mark.parametrize("flags", [Deltas(text=True), Deltas(thoughts=True), Deltas(text=True, thoughts=True)])
async def test_tracer_by_gateway_never_sees_a_delta_under_any_flag(tmp_path: Path, flags: Deltas) -> None:
    tracer = _Recorder()
    follower, chat = _Follower(flags), FakeChat()
    flow = _flow(tmp_path, _Streaming(), tracer=TracerByGateway({"ws": tracer}), followers={"ws": follower})
    await asyncio.wait_for(flow.handle(_dm(gateway="ws"), chat), 5)
    assert not [e for e in tracer.events if isinstance(e, (TextDelta, ThoughtDelta))]
    assert [e for e in follower.followed.events if isinstance(e, (TextDelta, ThoughtDelta))]


async def test_a_gateway_named_with_none_gets_no_trace(tmp_path: Path) -> None:
    default = _Recorder()
    flow = _flow(tmp_path, _Streaming(), tracer=TracerByGateway({"ws": None}, default=default))
    await asyncio.wait_for(flow.handle(_dm(gateway="ws"), FakeChat()), 5)
    assert default.events == []


async def test_pi_sends_no_text_when_only_thoughts_were_asked() -> None:
    events, _ = await _pi_turn(Deltas(thoughts=True))
    assert not [e for e in events if isinstance(e, TextDelta)]
    assert [e.text for e in events if isinstance(e, ThoughtDelta)] == [THOUGHT]
