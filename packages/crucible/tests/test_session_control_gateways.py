# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The runtime's session modes and its own commands past the runtime: the flow
handing a person's ``/`` message to the runtime as written only where the
profile says so, the ws gateway's ``set_mode`` frame and the journal's
``session_modes`` / ``runtime_commands`` events, the http gateway's mode route. Real sockets
on a port the system picks; the runtime a stand-in that says what it was
asked."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from crucible.flows.agent_flow import AgentFlow
from crucible.flows.coalescer import MessageCoalescer
from crucible.gateways.http import HttpChatClient, HttpHub, TokenCallers
from crucible.gateways.journal import (
    EV_RUNTIME_COMMANDS,
    EV_SESSION_MODES,
    TurnJournal,
    journal_call_event,
)
from crucible.gateways.ws.client import WsChatClient
from crucible.gateways.ws.hub import WsHub
from crucible.ports.agent.runtime import RuntimeStats
from crucible.ports.agent.session_control import (
    MODE_REFUSED_NO_SESSION,
    MODE_REFUSED_OFF,
    MODE_REFUSED_UNKNOWN,
    CommandsAvailable,
    ModeRefused,
    RuntimeCommand,
    SessionMode,
    SessionModes,
    reads_as_command,
)
from crucible.ports.chat.types import (
    Attachment,
    ConversationRef,
    EventReport,
    IncomingMessage,
)
from crucible.ports.traces import TurnCalls
from crucible.runtimes.pi.profiles import PiProfile
from crucible.runtimes.pi.session import PiResult
from crucible.store.base import derive_runtime_session_id
from crucible.store.sql import SqlStore, sqlite_url

PROFILE = PiProfile(name="helper", config_dir=Path("agents/helper"), timeout=5.0)
MODES = SessionModes(
    current="default", available=(SessionMode("default", "Manual", "Always ask"), SessionMode("acceptEdits", "Accept edits")),
)
COMMANDS = CommandsAvailable((RuntimeCommand("status", "Display the session."), RuntimeCommand("review", "Review.", "instructions")))


class _Runtime:
    """The runtime and its control: says the modes and the commands on every
    turn, answers what it is asked to, and passes commands when told to."""

    def __init__(self, *, passes: bool = True) -> None:
        self.passes = passes
        self.memory = True
        self.prompts: list[str] = []
        self.as_commands: list[bool] = []
        self.joined: list[str] = []
        self.modes_set: list[tuple[str, str, str]] = []

    async def run_stateful(self, profile, session_id, message, *, on_event=None, cwd=None, images=(), deltas=None, as_command=False):
        self.prompts.append(message)
        self.as_commands.append(as_command)
        assert on_event is not None
        on_event(MODES)
        on_event(COMMANDS)
        return PiResult(text="ran" if as_command else "answered")

    async def run_stateless(self, profile, message, *, on_event=None, images=()):
        raise AssertionError("stateful only")

    def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def drop_agent_sessions(self, agent: str) -> int:
        return 0

    async def has_memory(self, agent: str, session_id: str) -> bool:
        return self.memory

    async def memory_updated_at(self, agent: str, session_id: str) -> datetime | None:
        return None

    async def reset(self, agent: str, session_id: str) -> None:
        pass

    async def drop_session(self, agent: str, session_id: str) -> bool:
        return False

    async def cancel(self, session_id: str) -> bool:
        return False

    async def join_turn(self, session_id: str, text: str) -> bool:
        self.joined.append(text)
        return True

    def passes_commands(self, profile) -> bool:
        return self.passes

    async def set_mode(self, agent: str, session_id: str, mode: str) -> SessionModes:
        self.modes_set.append((agent, session_id, mode))
        if not self.passes:
            raise ModeRefused(MODE_REFUSED_OFF, "session control is off")
        if mode == "gone":
            raise ModeRefused(MODE_REFUSED_NO_SESSION, "no live session")
        if not MODES.offers(mode):
            raise ModeRefused(MODE_REFUSED_UNKNOWN, f"no mode {mode!r}")
        return replace(MODES, current=mode)

    def stats(self) -> RuntimeStats:
        return RuntimeStats(alive=0, busy=0, capacity=1, waiting=0)


def _message(text: str, **extra: Any) -> IncomingMessage:
    ref = ConversationRef(channel_id="c1", conversation_id="c1", message_id=f"m-{text}-{len(extra)}")
    return IncomingMessage(
        ref=ref, text=text, user_id="u1", username="roman", timestamp=datetime.now(timezone.utc), **extra,
    )


class _Chat:
    """Takes what the flow says, and nothing else."""

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def post_reply(self, ref, text, *, hop_depth=0):
        self.replies.append(text)

    async def post_notice(self, ref, text, *, code=""):
        self.replies.append(f"notice: {text}")

    async def add_reaction(self, ref, emoji):
        pass

    async def remove_reaction(self, ref, emoji):
        pass


@pytest.mark.parametrize(
    ("message", "passes", "as_written"),
    [
        (_message("/status"), True, True),
        (_message("  /review the diff "), True, True),
        (_message("/status"), False, False),
        (_message("/status", synthetic=True), True, False),
        (_message("/status", engine_started=True), True, False),
        (_message("/status", is_from_bot=True), True, False),
        (_message("/status", event=EventReport(source="monitor", text="disk full")), True, False),
        (_message("/status", attachments=(Attachment(name="notes.txt", path="/nowhere/notes.txt", mime="text/plain"),)), True, False),
        (_message("/status", output_schema={"type": "object"}), True, False),
        (_message("what does /status do?"), True, False),
    ],
)
async def test_a_persons_command_goes_to_the_runtime_as_written_only_where_it_passes(
    tmp_path: Path, message: IncomingMessage, passes: bool, as_written: bool,
) -> None:
    runtime = _Runtime(passes=passes)
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        flow = AgentFlow(runtime, PROFILE, store, agent_name="helper", control=runtime)  # type: ignore[arg-type]
        # A conversation going on: a command is never its first turn.
        await flow.handle(_message("hello"), _Chat())  # type: ignore[arg-type]
        await flow.handle(message, _Chat())  # type: ignore[arg-type]
    finally:
        await store.close()
    prompt, as_command = runtime.prompts[1], runtime.as_commands[1]
    assert as_command is as_written
    if as_written:
        assert prompt == message.text.strip()
    else:
        assert not reads_as_command(prompt) and message.text.strip() in prompt


@pytest.mark.parametrize("memory", [True, False], ids=["new-conversation", "runtime-forgot"])
async def test_a_command_on_the_first_turn_reaches_the_model_as_words_with_the_history(
    tmp_path: Path, memory: bool,
) -> None:
    """A conversation the store never saw, or one whose memory the runtime
    lost: the turn replays the history, and a command would skip it — so the
    message goes to the model with its speaker line."""
    runtime = _Runtime()
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        flow = AgentFlow(runtime, PROFILE, store, agent_name="helper", control=runtime)  # type: ignore[arg-type]
        if not memory:
            await flow.handle(_message("hello"), _Chat())  # type: ignore[arg-type]
            runtime.memory = False
        await flow.handle(_message("/status"), _Chat())  # type: ignore[arg-type]
    finally:
        await store.close()
    assert runtime.as_commands[-1] is False
    assert not reads_as_command(runtime.prompts[-1]) and "/status" in runtime.prompts[-1]


async def test_commands_in_a_batch_of_several_reach_the_model_as_words(tmp_path: Path) -> None:
    runtime = _Runtime()
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        flow = AgentFlow(runtime, PROFILE, store, agent_name="helper", control=runtime)  # type: ignore[arg-type]
        await flow.handle(_message("hello"), _Chat())  # type: ignore[arg-type]
        await flow.handle_batch([_message("/status"), _message("and hello", kind="dm")], _Chat())  # type: ignore[arg-type]
    finally:
        await store.close()
    prompt = runtime.prompts[-1]
    assert not reads_as_command(prompt) and "/status" in prompt and runtime.as_commands == [False, False]


class _Holding(_Runtime):
    """Holds its turn until told to end it."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def run_stateful(self, profile, session_id, message, *, on_event=None, cwd=None, images=(), deltas=None, as_command=False):
        self.prompts.append(message)
        await self.release.wait()
        return PiResult(text="done")


async def test_a_command_is_never_put_to_the_running_turn(tmp_path: Path) -> None:
    runtime = _Holding()
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        flow = AgentFlow(runtime, PROFILE, store, agent_name="helper", control=runtime)  # type: ignore[arg-type]
        running = asyncio.ensure_future(flow.handle(_message("hello"), _Chat()))  # type: ignore[arg-type]
        async with asyncio.timeout(5):
            while not runtime.prompts:
                await asyncio.sleep(0.01)
            command = await flow.join(_message("/status"), _Chat())  # type: ignore[arg-type]
            words = await flow.join(_message("and more"), _Chat())  # type: ignore[arg-type]
            runtime.release.set()
            await running
    finally:
        runtime.release.set()
        await store.close()
    assert command is None and words is not None
    assert len(runtime.joined) == 1 and "and more" in runtime.joined[0]


async def test_the_flow_sets_the_mode_of_the_conversations_session(tmp_path: Path) -> None:
    runtime = _Runtime()
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        flow = AgentFlow(runtime, PROFILE, store, agent_name="helper", control=runtime)  # type: ignore[arg-type]
        modes = await MessageCoalescer(flow, agent="helper").set_mode("c1", "acceptEdits")
        without = AgentFlow(runtime, PROFILE, store, agent_name="helper")  # type: ignore[arg-type]
        with pytest.raises(ModeRefused) as refused:
            await without.set_mode("c1", "acceptEdits")
    finally:
        await store.close()
    assert modes.current == "acceptEdits"
    assert runtime.modes_set == [("helper", derive_runtime_session_id("helper", "c1"), "acceptEdits")]
    assert refused.value.code == MODE_REFUSED_OFF


def test_the_journal_carries_the_modes_and_the_commands_as_data() -> None:
    journal = TurnJournal()
    calls = TurnCalls()
    journal_call_event(journal, calls, MODES)
    journal_call_event(journal, calls, COMMANDS)
    [modes, commands] = journal.since(0)
    assert (modes.type, modes.payload) == (EV_SESSION_MODES, {
        "current": "default",
        "available": [
            {"id": "default", "name": "Manual", "description": "Always ask"},
            {"id": "acceptEdits", "name": "Accept edits", "description": ""},
        ],
    })
    assert (commands.type, commands.payload) == (EV_RUNTIME_COMMANDS, {"commands": [
        {"name": "status", "description": "Display the session.", "inputHint": ""},
        {"name": "review", "description": "Review.", "inputHint": "instructions"},
    ]})
    assert len(calls) == 0


class _WsStack:
    def __init__(self, tmp_path: Path, *, passes: bool = True) -> None:
        self.runtime = _Runtime(passes=passes)
        self.store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
        self.hub = WsHub("127.0.0.1", 0, {"svc": ("tok", None)})
        self.chat = WsChatClient(self.hub, "helper")
        self.flow = AgentFlow(
            self.runtime, PROFILE, self.store, agent_name="helper",  # type: ignore[arg-type]
            followers={"ws": self.chat}, control=self.runtime,  # type: ignore[arg-type]
        )
        self.hub.register_agent("helper", MessageCoalescer(self.flow, agent="helper"), self.chat)

    async def __aenter__(self) -> "_WsStack":
        await self.hub.start()
        self.session = aiohttp.ClientSession()
        self.ws = await self.session.ws_connect(
            f"http://127.0.0.1:{self.hub.port}/ws", headers={"Authorization": "Bearer tok"},
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.ws.close()
        await self.session.close()
        await self.hub.stop()
        await self.store.close()

    async def hello(self) -> None:
        await self.ws.send_json({"type": "hello", "protocol": 2, "features": ["turns"]})
        assert (await self.ws.receive_json(timeout=2))["type"] == "hello"

    async def until(self, done, timeout: float = 3.0) -> list[dict]:
        frames: list[dict] = []
        while not frames or not done(frames[-1]):
            frames.append(await self.ws.receive_json(timeout=timeout))
        return frames


def _turn_finished(frame: dict) -> bool:
    return frame["type"] == "event" and frame["event"]["type"] == "turn.finished"


async def test_a_ws_service_reads_the_modes_and_the_commands_in_the_journal_and_runs_a_command(tmp_path: Path) -> None:
    async with _WsStack(tmp_path) as stack:
        await stack.hello()
        await stack.ws.send_json({"type": "message", "agent": "helper", "conversation_id": "c1", "text": "hello"})
        await stack.until(_turn_finished)
        await stack.ws.send_json({"type": "message", "agent": "helper", "conversation_id": "c1", "text": "/status"})
        frames = await stack.until(_turn_finished)
    events = {f["event"]["type"]: f for f in frames if f["type"] == "event"}
    assert events["session_modes"]["event"]["current"] == "default" and events["session_modes"]["turn_id"]
    assert [c["name"] for c in events["runtime_commands"]["event"]["commands"]] == ["status", "review"]
    assert events["message"]["event"]["text"] == "ran"
    assert stack.runtime.prompts[-1] == "/status" and stack.runtime.as_commands == [False, True]


async def test_a_set_mode_frame_is_answered_and_journaled(tmp_path: Path) -> None:
    async with _WsStack(tmp_path) as stack:
        await stack.hello()
        await stack.ws.send_json({"type": "set_mode", "agent": "helper", "conversation_id": "c1", "mode": "acceptEdits"})
        frames = await stack.until(lambda f: f["type"] in ("mode_set", "error"))
        await stack.ws.send_json({"type": "set_mode", "agent": "helper", "conversation_id": "c1", "mode": "dontAsk"})
        unknown = await stack.ws.receive_json(timeout=2)
        await stack.ws.send_json({"type": "set_mode", "agent": "helper", "conversation_id": "c1", "mode": "gone"})
        no_session = await stack.ws.receive_json(timeout=2)
        await stack.ws.send_json({"type": "set_mode", "agent": "helper", "conversation_id": "c1"})
        invalid = await stack.ws.receive_json(timeout=2)
        await stack.ws.send_json({"type": "set_mode", "agent": "nobody", "conversation_id": "c1", "mode": "plan"})
        stranger = await stack.ws.receive_json(timeout=2)
    [event, answer] = frames
    assert event["type"] == "event" and event["event"]["type"] == "session_modes" and event["turn_id"] == ""
    assert event["event"]["current"] == "acceptEdits" and event["conversation_id"] == "c1"
    assert answer == {"type": "mode_set", "agent": "helper", "conversation_id": "c1", "mode": "acceptEdits"}
    # The conversation as the flow keys it: the service's namespace on it.
    assert stack.runtime.modes_set[0] == ("helper", derive_runtime_session_id("helper", "svc:c1"), "acceptEdits")
    assert (unknown["type"], unknown["code"], unknown["conversation_id"]) == ("error", "unknown_mode", "c1")
    assert (no_session["type"], no_session["code"]) == ("error", "no_session")
    assert (invalid["type"], invalid["code"]) == ("error", "validation")
    assert (stranger["type"], stranger["code"]) == ("error", "validation")


async def test_a_set_mode_frame_is_refused_with_the_setting_off_and_without_a_hello(tmp_path: Path) -> None:
    async with _WsStack(tmp_path, passes=False) as stack:
        await stack.ws.send_json({"type": "set_mode", "agent": "helper", "conversation_id": "c1", "mode": "acceptEdits"})
        no_hello = await stack.ws.receive_json(timeout=2)
        await stack.ws.close()
        stack.ws = await stack.session.ws_connect(
            f"http://127.0.0.1:{stack.hub.port}/ws", headers={"Authorization": "Bearer tok"},
        )
        await stack.hello()
        await stack.ws.send_json({"type": "set_mode", "agent": "helper", "conversation_id": "c1", "mode": "acceptEdits"})
        off = await stack.ws.receive_json(timeout=2)
        await stack.ws.send_json({"type": "message", "agent": "helper", "conversation_id": "c1", "text": "/status"})
        await stack.until(_turn_finished)
    assert (no_hello["type"], no_hello["code"]) == ("error", "protocol")
    assert (off["type"], off["code"]) == ("error", "session_control_off")
    [prompt] = stack.runtime.prompts
    assert not reads_as_command(prompt) and "/status" in prompt


class _ModeSink:
    """An http agent's sink that sets modes as it is told."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    def submit(self, msg, chat) -> None:
        raise AssertionError("no message here")

    def submit_tracked(self, msg, chat) -> asyncio.Future:
        raise AssertionError("no message here")

    async def set_mode(self, conversation_id: str, mode: str) -> SessionModes:
        self.asked.append((conversation_id, mode))
        if mode == "off":
            raise ModeRefused(MODE_REFUSED_OFF, "session control is off")
        if not MODES.offers(mode):
            raise ModeRefused(MODE_REFUSED_UNKNOWN, f"no mode {mode!r}")
        return replace(MODES, current=mode)


async def _post(session: aiohttp.ClientSession, port: int, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    headers = {"Authorization": "Bearer tok-portal", "X-User-Id": "u-7"}
    async with session.post(
        f"http://127.0.0.1:{port}/v1/agents/helper/conversations/c1/mode", json=body, headers=headers,
    ) as response:
        return response.status, await response.json()


async def test_the_http_gateway_sets_a_mode_and_refuses_with_the_reasons_code() -> None:
    hub = HttpHub("127.0.0.1", 0, TokenCallers({"portal": ("tok-portal", None)}))
    sink = _ModeSink()
    hub.register_agent("helper", sink, HttpChatClient(hub.turns, "helper"))  # type: ignore[arg-type]
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ok = await _post(session, hub.port, {"mode": "acceptEdits"})
            unknown = await _post(session, hub.port, {"mode": "dontAsk"})
            off = await _post(session, hub.port, {"mode": "off"})
            missing = await _post(session, hub.port, {})
            # With a turn running in the conversation, its journal says it too.
            turn, _ = hub.turns.start(agent="helper", conversation=sink.asked[0][0], owner="portal", client_message_id="m1")
            during = await _post(session, hub.port, {"mode": "default"})
    finally:
        await hub.stop()
    assert during[0] == 200
    [journaled] = [e for e in turn.journal.since(0) if e.type == EV_SESSION_MODES]
    assert journaled.payload["current"] == "default"
    assert ok == (200, {
        "current": "acceptEdits",
        "available": [
            {"id": "default", "name": "Manual", "description": "Always ask"},
            {"id": "acceptEdits", "name": "Accept edits", "description": ""},
        ],
    })
    assert (unknown[0], unknown[1]["error"]["code"]) == (422, "unknown_mode")
    assert (off[0], off[1]["error"]["code"]) == (409, "session_control_off")
    assert missing[0] == 422
    # The caller's own conversation, the same each time.
    assert len({key for key, _ in sink.asked}) == 1 and [mode for _, mode in sink.asked] == ["acceptEdits", "dontAsk", "off", "default"]


def test_reading_as_a_command_is_a_slash_past_the_whitespace() -> None:
    assert reads_as_command("/status") and reads_as_command(" \n/status") and not reads_as_command("a /status")
    assert not reads_as_command("")
