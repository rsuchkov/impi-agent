# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a tool did, past the runtime: a call's kind, title and files and the
model's plan go to the journal (``tool.started``, ``plan``) for http and ws
alike; a built-in tool's output goes to a ws service granted it and asking —
as a live ``tool_output`` frame — and nowhere else: not the journal (nor its
replay), the trace or the record of calls a view reads back, the telemetry."""

import asyncio
from pathlib import Path
from typing import Any

import aiohttp

from crucible.flows.agent_flow import AgentFlow
from crucible.flows.coalescer import MessageCoalescer
from crucible.gateways.journal import EV_PLAN, TurnJournal, journal_call_event
from crucible.gateways.ws.client import WsChatClient
from crucible.gateways.ws.hub import WsHub
from crucible.gateways.ws.turns import TOOL_OUTPUT_TEXT_MAX
from crucible.ports.agent.events import (
    OUTPUT_DIFF,
    OUTPUT_TERMINAL,
    PlanEntry,
    PlanUpdated,
    ToolFinished,
    ToolOutput,
    ToolStarted,
)
from crucible.ports.agent.runtime import Deltas
from crucible.ports.traces import TurnCalls
from crucible.runtimes.pi.profiles import PiProfile
from crucible.runtimes.pi.session import PiResult
from crucible.store.sql import SqlStore, sqlite_url

PROFILE = PiProfile(name="helper", config_dir=Path("agents/helper"), timeout=5.0)
OUTPUT = "OUTPUT-OF-A-TOOL-5f3a"
BOUND_S = 10.0


class _Working:
    """Edits a file and runs a command, with a plan; sends the tools' output
    when the turn asked for it, as a runtime does."""

    def __init__(self) -> None:
        self.asked: list[Any] = []

    async def run_stateful(self, profile, session_id, message, *, on_event=None, cwd=None, images=(), deltas=None, as_command=False):
        self.asked.append(deltas)
        assert on_event is not None
        on_event(PlanUpdated((PlanEntry("Change a.txt", "in_progress", "high"),)))
        on_event(ToolStarted(call_id="c1", tool="edit", args={"path": "a.txt"}, kind="edit", locations=("a.txt",)))
        if deltas is not None and deltas.tool_output:
            on_event(ToolOutput(call_id="c1", tool="edit", form=OUTPUT_DIFF, path="a.txt", old="one", new=OUTPUT))
        on_event(ToolFinished(call_id="c1", tool="edit"))
        on_event(ToolStarted(call_id="c2", tool="Bash", args={"command": "ls"}, kind="execute", title="ls"))
        if deltas is not None and deltas.tool_output:
            on_event(ToolOutput(call_id="c2", tool="Bash", form=OUTPUT_TERMINAL, text=OUTPUT + "x" * TOOL_OUTPUT_TEXT_MAX))
        on_event(ToolFinished(call_id="c2", tool="Bash"))
        return PiResult(text="done", tool_calls=["edit", "Bash"])

    async def run_stateless(self, profile, message, *, on_event=None, images=()):
        raise AssertionError("stateful only")

    def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def drop_agent_sessions(self, agent: str) -> int:
        return 0


class _Seen:
    """Every event a trace was shown, and every record the telemetry got."""

    def __init__(self) -> None:
        self.events: list[object] = []

    # TurnTracer / ActiveTrace
    def begin(self, record, chat, *, anchor=None, gateway=""):
        return self

    def on_event(self, event) -> None:
        self.events.append(event)

    async def end(self, *, interrupted: bool = False) -> None:
        return None

    # Telemetry
    def record(self, event) -> None:
        self.events.append(event)


class _Stack:
    def __init__(self, tmp_path: Path, **hub_kw: Any) -> None:
        self.runtime = _Working()
        self.seen = _Seen()
        self.store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
        self.hub = WsHub("127.0.0.1", 0, {"svc": ("tok", None)}, **hub_kw)
        self.chat = WsChatClient(self.hub, "helper")
        self.flow = AgentFlow(
            self.runtime, PROFILE, self.store, agent_name="helper", followers={"ws": self.chat},
            tracer=self.seen, telemetry=self.seen,  # type: ignore[arg-type]
        )
        self.hub.register_agent("helper", MessageCoalescer(self.flow, agent="helper"), self.chat)

    async def __aenter__(self) -> "_Stack":
        await self.hub.start()
        self.session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.session.close()
        await self.hub.stop()
        await self.store.close()

    async def turn(self, *features: str) -> tuple[dict, list[dict]]:
        ws = await self.session.ws_connect(f"http://127.0.0.1:{self.hub.port}/ws", headers={"Authorization": "Bearer tok"})
        await ws.send_json({"type": "hello", "protocol": 2, "features": list(features)})
        hello = await ws.receive_json(timeout=2)
        await ws.send_json({"type": "message", "agent": "helper", "conversation_id": "c1", "text": "go"})
        frames: list[dict] = []
        while not frames or not (frames[-1]["type"] == "event" and frames[-1]["event"]["type"] == "turn.finished"):
            frames.append(await ws.receive_json(timeout=3))
        await ws.close()
        return hello, frames


async def test_a_service_granted_tool_output_and_asking_gets_it_live_and_nothing_keeps_it(tmp_path: Path) -> None:
    async with asyncio.timeout(BOUND_S):
        async with _Stack(tmp_path, deltas={"svc": Deltas(tool_output=True)}) as stack:
            hello, frames = await stack.turn("turns", "tool_output")
            journal = stack.hub.turns.journal("svc:c1")
            assert journal is not None
            kept = repr(journal.since(0))
    assert hello["features"] == ["turns", "tool_output"]
    assert stack.runtime.asked == [Deltas(tool_output=True)]
    kinds = [f["event"]["type"] if f["type"] == "event" else f["type"] for f in frames]
    assert kinds == [
        "turn.started", "plan", "tool.started", "tool_output", "tool.finished", "tool.started", "tool_output",
        "tool.finished", "message", "turn.finished",
    ]
    events = {f["event"]["type"]: f["event"] for f in frames if f["type"] == "event"}
    assert events["plan"]["entries"] == [{"content": "Change a.txt", "status": "in_progress", "priority": "high"}]
    started = [f["event"] for f in frames if f["type"] == "event" and f["event"]["type"] == "tool.started"]
    assert [(e["kind"], e["title"], e["locations"]) for e in started] == [("edit", "", ["a.txt"]), ("execute", "ls", [])]
    diff, terminal = [f for f in frames if f["type"] == "tool_output"]
    turn_id = frames[0]["turn_id"]
    assert diff == {
        "type": "tool_output", "agent": "helper", "conversation_id": "c1", "turn_id": turn_id,
        "call_id": "c1", "tool": "edit", "form": "diff", "path": "a.txt", "old": "one", "new": OUTPUT,
    }
    # A text past what a frame carries is cut, and the frame says so.
    assert terminal["form"] == "terminal" and terminal["cut"] is True and len(terminal["text"]) == TOOL_OUTPUT_TEXT_MAX
    assert "seq" not in diff
    # Nothing keeps it: not the journal, the trace, the telemetry.
    assert OUTPUT not in kept
    assert not [e for e in stack.seen.events if isinstance(e, ToolOutput)] and OUTPUT not in repr(stack.seen.events)


async def test_without_the_operators_say_or_the_services_ask_no_output_is_sent_or_asked_for(tmp_path: Path) -> None:
    async with asyncio.timeout(BOUND_S):
        async with _Stack(tmp_path) as stack:
            hello, frames = await stack.turn("turns", "tool_output")
        (tmp_path / "not-asked").mkdir()
        async with _Stack(tmp_path / "not-asked", deltas={"svc": Deltas(tool_output=True)}) as quiet:
            quiet_hello, quiet_frames = await quiet.turn("turns")
    assert hello["features"] == ["turns"] and quiet_hello["features"] == ["turns"]
    assert stack.runtime.asked == [Deltas()] and quiet.runtime.asked == [Deltas()]
    assert not [f for f in frames + quiet_frames if f["type"] == "tool_output"]
    # What a call is about still reaches the journal: it is not a result.
    assert [f["event"]["kind"] for f in frames if f["type"] == "event" and f["event"]["type"] == "tool.started"] == ["edit", "execute"]


def test_the_journal_writes_a_calls_detail_and_the_plan_and_never_a_tools_output() -> None:
    journal, calls = TurnJournal(), TurnCalls()
    for event in (
        ToolStarted(call_id="c1", tool="Edit", args={}, caption="Editing", kind="edit", title="Edit a.txt", locations=("a.txt",)),
        ToolOutput(call_id="c1", tool="Edit", form=OUTPUT_DIFF, path="a.txt", old="x", new=OUTPUT),
        PlanUpdated((PlanEntry("Step", "pending"),)),
        ToolFinished(call_id="c1", tool="Edit"),
    ):
        journal_call_event(journal, calls, event)
    wire = [e.to_wire() for e in journal.since(0)]
    assert [w["type"] for w in wire] == ["tool.started", EV_PLAN, "tool.finished"]
    assert (wire[0]["kind"], wire[0]["title"], wire[0]["locations"], wire[0]["caption"]) == ("edit", "Edit a.txt", ["a.txt"], "Editing")
    assert wire[1]["entries"] == [{"content": "Step", "status": "pending", "priority": ""}]
    assert OUTPUT not in repr(wire)
    # The record of calls a view reads back later keeps no output either.
    assert OUTPUT not in repr(calls.calls)


def test_a_followed_turn_sends_tool_output_only_when_it_was_granted() -> None:
    from crucible.gateways.ws.turns import WsTurns
    from crucible.ports.chat.types import ConversationRef, IncomingMessage

    sent: list[dict] = []
    turns = WsTurns(lambda conversation, frame: sent.append(frame))
    msg = IncomingMessage(
        ref=ConversationRef(channel_id="svc:c1", conversation_id="svc:c1", message_id="m"), text="x",
        user_id="u", username="u", kind="dm",
    )
    output = ToolOutput(call_id="c1", tool="bash", form=OUTPUT_TERMINAL, text=OUTPUT)
    turns.follow("helper", msg, "t1", Deltas(text=True), lambda conversation, frame: sent.append(frame)).on_event(output)
    assert OUTPUT not in repr(sent)
    turns.follow("helper", msg, "t2", Deltas(tool_output=True), lambda conversation, frame: sent.append(frame)).on_event(output)
    assert [f["type"] for f in sent if f["type"] != "event"] == ["tool_output"]
