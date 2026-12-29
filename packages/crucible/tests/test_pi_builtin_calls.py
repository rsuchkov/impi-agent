# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The pi driver and the runtime's built-in calls: what a call says of itself
(the kind of call, the file it names), the tools' output sent only when the
turn asked for it and never for a tool of the engine's — and the profile's
``runtime.confirm`` refused for what is not a built-in, handed to the tool
bridge for what is."""

import asyncio
from pathlib import Path

import pytest

from crucible.ports.agent import AgentSpec
from crucible.ports.agent.events import (
    OUTPUT_DIFF,
    OUTPUT_TERMINAL,
    OUTPUT_TEXT,
    ToolFinished,
    ToolOutput,
    ToolStarted,
)
from crucible.ports.agent.runtime import Deltas
from crucible.runtimes.common.limits import TurnLimits
from crucible.runtimes.pi.builtins import builtin_outputs
from crucible.runtimes.pi.profiles import build_pi_profile, narrow_pi_profile
from crucible.runtimes.pi.runtime import CONFIRM_ENV, spawn_fingerprint
from crucible.runtimes.pi.session import PiRpcSession
from tests.fakes.fake_transport import FakeTransport

TURN_BOUND_S = 5.0

_CALLS = (
    ("c1", "edit", {"path": "a.txt", "edits": [{"oldText": "one", "newText": "two"}, {"oldText": "x", "newText": "y"}]}, "Edited"),
    ("c2", "write", {"path": "b.txt", "content": "hello\n"}, "Wrote"),
    ("c3", "bash", {"command": "ls"}, "a.txt\nb.txt\n"),
    ("c4", "read", {"path": "a.txt"}, "two\n"),
    ("c5", "whoami", {"q": 1}, '{"secret": "of the engine\'s tool"}'),
)


def _reactor(transport: FakeTransport):
    def react(command: dict) -> None:
        if command.get("type") != "prompt":
            return
        transport.emit({"type": "agent_start"})
        for call_id, name, args, said in _CALLS:
            transport.emit({"type": "tool_execution_start", "toolCallId": call_id, "toolName": name, "args": args})
            transport.emit({
                "type": "tool_execution_end", "toolCallId": call_id, "toolName": name, "isError": False,
                "result": {"content": [{"type": "text", "text": said}], "details": {}},
            })
        transport.emit({"type": "agent_end", "messages": []})
        transport.emit({"type": "agent_settled", "aborted": False})

    return react


async def _turn(deltas: Deltas) -> list[object]:
    transport = FakeTransport()
    transport._reactor = _reactor(transport)
    seen: list[object] = []
    session = PiRpcSession(transport)
    session.start()
    async with asyncio.timeout(TURN_BOUND_S):
        await session.prompt("hi", limits=TurnLimits(timeout=2.0), on_event=seen.append, deltas=deltas)
    return seen


async def test_a_built_in_call_says_its_kind_and_file_and_a_tool_of_the_engines_says_neither() -> None:
    seen = await _turn(Deltas())
    started = [(e.tool, e.kind, e.locations, e.title) for e in seen if isinstance(e, ToolStarted)]
    assert started == [
        ("edit", "edit", ("a.txt",), ""), ("write", "edit", ("b.txt",), ""), ("bash", "execute", (), ""),
        ("read", "read", ("a.txt",), ""), ("whoami", "", (), ""),
    ]
    assert not [e for e in seen if isinstance(e, ToolOutput)]


async def test_a_turn_that_asked_for_tool_output_gets_the_built_ins_and_nothing_of_the_engines() -> None:
    seen = await _turn(Deltas(tool_output=True))
    outputs = [(o.call_id, o.tool, o.form, o.text, o.path, o.old, o.new) for o in seen if isinstance(o, ToolOutput)]
    assert outputs == [
        ("c1", "edit", OUTPUT_DIFF, "", "a.txt", "one", "two"),
        ("c1", "edit", OUTPUT_DIFF, "", "a.txt", "x", "y"),
        ("c2", "write", OUTPUT_DIFF, "", "b.txt", None, "hello\n"),
        ("c3", "bash", OUTPUT_TERMINAL, "a.txt\nb.txt\n", "", None, ""),
        ("c4", "read", OUTPUT_TEXT, "two\n", "", None, ""),
    ]
    # Each before its call's end.
    order = [(type(e).__name__, getattr(e, "call_id", "")) for e in seen if isinstance(e, (ToolOutput, ToolFinished))]
    assert order.index(("ToolOutput", "c3")) < order.index(("ToolFinished", "c3"))


def test_a_failed_built_in_says_what_it_said_and_not_the_change_it_was_asked_for() -> None:
    failed = builtin_outputs(
        "c1", "edit", {"path": "a.txt", "edits": [{"oldText": "one", "newText": "two"}]},
        {"content": [{"type": "text", "text": "oldText not found"}]}, failed=True,
    )
    assert [(o.form, o.text) for o in failed] == [(OUTPUT_TEXT, "oldText not found")]
    assert builtin_outputs("c9", "whoami", {}, {"content": [{"type": "text", "text": "x"}]}, failed=False) == []


def _spec(tmp_path: Path, **kwargs) -> AgentSpec:
    return AgentSpec(name="a", display_name="A", role="r", description="", profile_dir=tmp_path, **kwargs)


def test_runtime_confirm_names_built_ins_only_and_reaches_the_bridge_for_the_tools_still_allowed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"runtime.confirm 'whoami' is not a built-in tool of this runtime"):
        build_pi_profile(_spec(tmp_path, tools=("bash", "whoami"), builtins_to_confirm=("whoami",)))
    profile = build_pi_profile(_spec(tmp_path, tools=("bash", "edit", "read"), builtins_to_confirm=("bash", "edit")))
    assert profile.builtins_to_confirm == ("bash", "edit")
    # What the process is started with names what it asks about: a change restarts it.
    assert spawn_fingerprint(profile) != spawn_fingerprint(build_pi_profile(_spec(tmp_path, tools=("bash", "edit", "read"))))
    narrowed = narrow_pi_profile(profile, tools=("bash", "read"), instructions="", env=None)
    assert narrowed.builtins_to_confirm == ("bash", "edit") and narrowed.tools == ("bash", "read")
    assert CONFIRM_ENV == "TOOL_CONFIRM"
