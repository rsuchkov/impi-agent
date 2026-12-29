"""The scheduler's prompt runner: a task's prompt goes to the runtime with no
session, on the profile the agent has when the task runs."""

from typing import Any, cast

import pytest

from crucible.ports.agent import AgentProfile, AgentRuntime
from crucible.ports.engine_turn import DispatchError
from impi.scheduling import RuntimePromptRunner


class StatelessRuntime:
    """Records what it was asked to run with no session, and answers with it."""

    def __init__(self) -> None:
        self.ran: list[tuple[Any, str]] = []

    async def run_stateless(self, profile: Any, text: str) -> str:
        self.ran.append((profile, text))
        return f"ran: {text}"


async def test_a_prompt_runs_with_no_session_on_the_profile_the_agent_has_now() -> None:
    runtime = StatelessRuntime()
    profiles = {"assistant": cast(AgentProfile, "first")}
    runner = RuntimePromptRunner(cast(AgentRuntime, runtime), profiles.get)
    assert await runner.run_prompt("assistant", "summarise the week") == "ran: summarise the week"
    # A reload between two runs: the next one takes the profile as it is then.
    profiles["assistant"] = cast(AgentProfile, "reloaded")
    await runner.run_prompt("assistant", "/not a command here")
    assert runtime.ran == [("first", "summarise the week"), ("reloaded", "/not a command here")]


async def test_a_prompt_for_an_agent_that_is_not_running_is_refused() -> None:
    runtime = StatelessRuntime()
    runner = RuntimePromptRunner(cast(AgentRuntime, runtime), lambda agent: None)
    with pytest.raises(DispatchError, match="'assistant' is not running"):
        await runner.run_prompt("assistant", "summarise the week")
    assert runtime.ran == []
