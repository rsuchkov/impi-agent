# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ToolRunner behind no door: the service a driver's own door hands its calls
to, with the agent and conversation already established."""

from typing import Any, ClassVar

import pytest

from crucible.ports.telemetry import ToolCalled
from crucible.ports.tool_service import (
    OUTCOME_CRASHED,
    OUTCOME_ERROR,
    OUTCOME_NO_SESSION,
    OUTCOME_NOT_ALLOWED,
    OUTCOME_NOT_IN_CONVERSATION,
    OUTCOME_OK,
    OUTCOME_UNAUTHORIZED,
    OUTCOME_UNKNOWN_TOOL,
    ToolAnswer,
)
from crucible.tools.base import (
    SPEAKS_TO_USER_NOTE,
    UNTRUSTED_NOTE,
    Tool,
    ToolContext,
    ToolError,
)
from crucible.tools.registry import ToolRegistry
from crucible.tools.runner import ToolRunner, conversation_tools


class _Directory:
    def list_agents(self) -> list:
        return []


class _Whoami(Tool):
    name: ClassVar[str] = "whoami"
    description: ClassVar[str] = "says which conversation called it"
    parameters: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return {"agent": ctx.agent_name, "session": ctx.runtime_session_id, "args": args}


class _Speaks(_Whoami):
    name: ClassVar[str] = "speaks"
    speaks_to_user: ClassVar[bool] = True


class _Quotes(_Whoami):
    name: ClassVar[str] = "quotes"
    returns_untrusted: ClassVar[bool] = True


class _Refuses(_Whoami):
    name: ClassVar[str] = "refuses"

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        raise ToolError("no such channel")


class _Crashes(_Whoami):
    name: ClassVar[str] = "crashes"

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")


class _Telemetry:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def record(self, event: Any) -> None:
        self.events.append(event)


def _runner(*, session_allowlists: dict[str, frozenset[str]] | None = None, telemetry: _Telemetry | None = None) -> ToolRunner:
    registry = ToolRegistry((_Whoami(), _Speaks(), _Quotes(), _Refuses(), _Crashes()))  # type: ignore[arg-type]
    return ToolRunner(
        registry, directory=_Directory(), admins={},  # type: ignore[arg-type]
        allowlists={"assistant": frozenset({"whoami", "speaks", "quotes", "refuses", "crashes"}), "other": frozenset({"whoami"})},
        session_allowlists=session_allowlists, telemetry=telemetry,
    )


async def test_a_call_runs_for_the_agent_and_conversation_the_door_named() -> None:
    answer = await _runner().call("assistant", "assistant--c1", "whoami", {"q": 1})
    assert answer == ToolAnswer(result={"agent": "assistant", "session": "assistant--c1", "args": {"q": 1}}, note="", error="", outcome=OUTCOME_OK)
    assert not answer.is_error and answer.text == '{"agent": "assistant", "session": "assistant--c1", "args": {"q": 1}}'


async def test_the_notes_go_beside_the_result_as_the_server_puts_them() -> None:
    spoke = await _runner().call("assistant", "assistant--c1", "speaks", {})
    assert spoke.note == SPEAKS_TO_USER_NOTE and spoke.text.endswith(f"\n\n{SPEAKS_TO_USER_NOTE}")
    quoted = await _runner().call("assistant", "assistant--c1", "quotes", {})
    assert quoted.result == {"untrusted": True, "note": UNTRUSTED_NOTE, "data": {"agent": "assistant", "session": "assistant--c1", "args": {}}}


async def test_refusals_carry_their_word_and_the_models_text() -> None:
    runner = _runner(session_allowlists={"assistant--narrow": frozenset({"speaks"})})
    assert (await runner.call("assistant", "", "nothing", {})).outcome == OUTCOME_UNKNOWN_TOOL
    assert (await runner.call("other", "", "speaks", {})).outcome == OUTCOME_NOT_ALLOWED
    narrow = await runner.call("assistant", "assistant--narrow", "whoami", {})
    assert (narrow.outcome, narrow.text) == (OUTCOME_NOT_IN_CONVERSATION, "tool error: not available in this conversation")
    assert (await runner.call("assistant", "assistant--narrow", "speaks", {})).outcome == OUTCOME_OK
    refused = await runner.call("assistant", "", "refuses", {})
    assert (refused.outcome, refused.error) == (OUTCOME_ERROR, "no such channel")
    crashed = await runner.call("assistant", "", "crashes", {})
    assert (crashed.outcome, crashed.error) == (OUTCOME_CRASHED, "internal tool error")


async def test_declared_is_the_conversations_set_or_the_agents() -> None:
    runner = _runner(session_allowlists={"assistant--narrow": frozenset({"speaks", "quotes"})})
    # In the registry's order, which is by name.
    assert [t.name for t in runner.declared("assistant", "assistant--wide")] == ["crashes", "quotes", "refuses", "speaks", "whoami"]
    assert [t.name for t in runner.declared("assistant", "assistant--narrow")] == ["quotes", "speaks"]
    assert [t.name for t in runner.declared("other", "")] == ["whoami"]
    spoken = next(t for t in runner.declared("assistant", "") if t.name == "speaks")
    assert SPEAKS_TO_USER_NOTE in spoken.description and spoken.parameters == {"type": "object", "properties": {}} and spoken.destructive
    assert runner.names == ["crashes", "quotes", "refuses", "speaks", "whoami"]


async def test_every_attempt_is_told_to_the_telemetry_the_doors_refusals_too() -> None:
    telemetry = _Telemetry()
    runner = _runner(telemetry=telemetry)
    await runner.call("assistant", "assistant--c1", "whoami", {})
    await runner.call("assistant", "assistant--c1", "refuses", {})
    runner.refuse("", "whoami", outcome=OUTCOME_UNAUTHORIZED, error="unauthorized")
    answer = runner.refuse("assistant", "whoami", outcome=OUTCOME_NO_SESSION, error="session required")
    assert (answer.outcome, answer.text) == (OUTCOME_NO_SESSION, "tool error: session required")
    told = [e for e in telemetry.events if isinstance(e, ToolCalled)]
    assert [(e.agent, e.tool, e.outcome) for e in told] == [
        ("assistant", "whoami", OUTCOME_OK), ("assistant", "refuses", OUTCOME_ERROR), ("", "whoami", OUTCOME_UNAUTHORIZED), ("assistant", "whoami", OUTCOME_NO_SESSION),
    ]
    assert all(e.duration_s >= 0 and e.started_at for e in told)


def test_the_telemetry_content_level_is_checked_at_build() -> None:
    with pytest.raises(ValueError, match="telemetry_content"):
        ToolRunner(ToolRegistry(()), directory=_Directory(), admins={}, allowlists={}, telemetry_content="all")  # type: ignore[arg-type]


def test_a_conversations_tools_are_its_own_set_within_its_agents() -> None:
    agents = {"assistant": frozenset({"read", "read_message"})}
    sessions = {"assistant--narrow": frozenset({"read", "bash"})}
    assert conversation_tools(agents, sessions, "assistant", "assistant--narrow") == frozenset({"read"})
    assert conversation_tools(agents, sessions, "assistant", "assistant--wide") == agents["assistant"]
    assert conversation_tools(agents, sessions, "assistant", "") == agents["assistant"]
    assert conversation_tools(agents, sessions, "nobody", "assistant--narrow") == frozenset()
