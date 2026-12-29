# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The application's rules over every call of a tool (ports.tool_policy), as
the tool runner asks them."""

from typing import Any, ClassVar

from crucible.ports.tool_policy import Pass, Refuse, Replace, Rewrite, ToolCall
from crucible.ports.tool_service import (
    OUTCOME_CALL_REFUSED,
    OUTCOME_OK,
    OUTCOME_RESULT_REFUSED,
)
from crucible.ports.turn import TurnScope
from crucible.python_runs import RunPythonSettings
from crucible.tools.base import Tool, ToolContext
from crucible.tools.registry import ToolRegistry
from crucible.tools.runner import ToolRunner
from crucible.turns import TurnRegistry


class _Search(Tool):
    name: ClassVar[str] = "search_issues"
    description: ClassVar[str] = "finds issues by a query"
    parameters: ClassVar[dict[str, Any]] = {"type": "object"}
    read_only: ClassVar[bool] = True

    def __init__(self) -> None:
        self.ran_with: list[dict[str, Any]] = []

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        self.ran_with.append(dict(args))
        return {"issues": [{"key": "PAY-1"}, {"key": "HR-7"}], "query": args.get("jql", "")}


class _Page(_Search):
    name: ClassVar[str] = "read_page"
    returns_untrusted: ClassVar[bool] = True

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        return {"text": "the page", "secret": "s3"}


class _Program(Tool):
    """A tool that calls tools, as run_python does."""

    name: ClassVar[str] = "program"
    description: ClassVar[str] = "calls what it is told to"
    parameters: ClassVar[dict[str, Any]] = {"type": "object"}
    calls_tools: ClassVar[bool] = True

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        assert ctx.nested is not None
        answer = await ctx.nested.call("search_issues", {"jql": "status = Open"})
        return {"outcome": answer.outcome, "result": answer.result}


class _Directory:
    def agent_user_ids(self):
        return frozenset()

    def list_agents(self):
        return []


class _Scoped:
    """A profile of access: the projects a person may see, from the turn."""

    def __init__(self) -> None:
        self.before_calls: list[ToolCall] = []
        self.after_calls: list[ToolCall] = []

    async def before(self, call: ToolCall) -> Pass | Refuse | Rewrite:
        self.before_calls.append(call)
        if call.tool != "search_issues":
            return Pass()
        projects = call.turn.attributes.get("my_app.projects", "") if call.turn is not None else ""
        if not projects:
            return Refuse("no projects are open to this person")
        return Rewrite({**call.args, "jql": f"({call.args.get('jql', '')}) AND project in ({projects})"},
                       note=f"narrowed to the projects open to the person: {projects}")

    async def after(self, call: ToolCall, result: Any) -> Pass | Refuse | Replace:
        self.after_calls.append(call)
        if call.tool == "read_page":
            return Replace({k: v for k, v in result.items() if k != "secret"})
        if call.tool == "search_issues":
            open_to = set(call.turn.attributes["my_app.projects"].split(",")) if call.turn is not None else set()
            return Replace({**result, "issues": [i for i in result["issues"] if i["key"].split("-")[0] in open_to]})
        return Pass()


def _runner(*policies, turns: TurnRegistry | None = None) -> tuple[ToolRunner, _Search]:
    search = _Search()
    runner = ToolRunner(
        ToolRegistry((search, _Page(), _Program())),  # type: ignore[arg-type]
        directory=_Directory(),  # type: ignore[arg-type]
        admins={},
        allowlists={"assistant": frozenset({"search_issues", "read_page", "program"})},
        turns=turns,
        call_policies=policies,
    )
    return runner, search


async def test_a_policy_narrows_the_call_tells_the_model_and_cuts_the_result_by_the_turns_facts() -> None:
    turns, policy = TurnRegistry(), _Scoped()
    runner, search = _runner(policy, turns=turns)
    async with turns.bind("s1", TurnScope(turn_id="t1", attributes={"my_app.projects": "PAY"})):
        answer = await runner.call("assistant", "s1", "search_issues", {"jql": "status = Open"})
    assert answer.outcome == OUTCOME_OK
    assert search.ran_with == [{"jql": "(status = Open) AND project in (PAY)"}]
    assert answer.result["issues"] == [{"key": "PAY-1"}]  # HR-7 was not the person's to see
    assert "narrowed to the projects open to the person: PAY" in answer.text
    assert policy.after_calls[0].args == search.ran_with[0]  # after sees the call as it ran


async def test_a_policy_refusal_runs_nothing_and_the_model_reads_why() -> None:
    runner, search = _runner(_Scoped())
    answer = await runner.call("assistant", "s1", "search_issues", {"jql": "x"})
    assert answer.outcome == OUTCOME_CALL_REFUSED and "no projects are open to this person" in answer.error
    assert search.ran_with == []


async def test_a_result_is_judged_before_the_engine_marks_text_other_people_wrote() -> None:
    runner, _ = _runner(_Scoped())
    answer = await runner.call("assistant", "s1", "read_page", {})
    assert answer.untrusted and answer.result["data"] == {"text": "the page"}


async def test_a_refused_result_keeps_it_from_the_model_and_says_the_call_ran() -> None:
    class _Withhold:
        async def before(self, call):
            return Pass()

        async def after(self, call, result):
            return Refuse("not for this channel")

    runner, search = _runner(_Withhold())
    answer = await runner.call("assistant", "s1", "search_issues", {"jql": "x"})
    assert answer.outcome == OUTCOME_RESULT_REFUSED and "not for this channel" in answer.error and "ran" in answer.error
    assert search.ran_with == [{"jql": "x"}]


async def test_policies_run_in_order_each_on_what_the_one_before_made_and_a_failing_one_refuses() -> None:
    seen: list[dict[str, Any]] = []

    class _AddLimit:
        async def before(self, call):
            return Rewrite({**call.args, "limit": 10})

        async def after(self, call, result):
            return Pass()

    class _Look:
        async def before(self, call):
            seen.append(dict(call.args))
            return Pass()

        async def after(self, call, result):
            return Pass()

    class _Broken:
        async def before(self, call):
            raise RuntimeError("the profile store is down")

        async def after(self, call, result):
            return Pass()

    runner, search = _runner(_AddLimit(), _Look())
    await runner.call("assistant", "s1", "search_issues", {"jql": "x"})
    assert seen == [{"jql": "x", "limit": 10}] and search.ran_with == [{"jql": "x", "limit": 10}]
    broken, search = _runner(_Broken(), _Look())
    answer = await broken.call("assistant", "s1", "search_issues", {"jql": "x"})
    assert answer.outcome == OUTCOME_CALL_REFUSED and search.ran_with == []


async def test_a_call_a_program_makes_goes_through_the_same_policy() -> None:
    turns, policy = TurnRegistry(), _Scoped()
    runner, search = _runner(policy, turns=turns)
    async with turns.bind("s1", TurnScope(turn_id="t1", attributes={"my_app.projects": "PAY"})):
        answer = await runner.call("assistant", "s1", "program", {})
    assert answer.result["outcome"] == OUTCOME_OK
    assert search.ran_with == [{"jql": "(status = Open) AND project in (PAY)"}]
    nested = [c for c in policy.before_calls if c.tool == "search_issues"]
    assert nested and nested[0].from_program and not policy.before_calls[0].from_program


async def test_a_programs_answer_carries_what_a_policy_told_of_its_calls() -> None:
    """The model reads the program's answer, not its calls' answers: the note
    of a rewrite rides there."""
    from crucible.python_runs import _Run

    turns = TurnRegistry()
    runner, _ = _runner(_Scoped(), turns=turns)

    class _Nested:
        declared = ()

        async def call(self, name, args):
            return await runner.call("assistant", "s1", name, args)

    run = _Run(_Nested(), RunPythonSettings(), ToolContext(agent_name="assistant", directory=_Directory()))  # type: ignore[arg-type]
    async with turns.bind("s1", TurnScope(turn_id="t1", attributes={"my_app.projects": "PAY"})):
        await run.call("search_issues", {"jql": "x"})
        await run.call("search_issues", {"jql": "y"})
    assert run.notes == ["narrowed to the projects open to the person: PAY"]  # once, however many calls


async def test_a_policy_that_fails_on_the_result_or_answers_nonsense_refuses() -> None:
    class _BrokenAfter:
        async def before(self, call):
            return Pass()

        async def after(self, call, result):
            raise RuntimeError("down")

    class _Nonsense:
        async def before(self, call):
            return "yes"

        async def after(self, call, result):
            return Pass()

    class _BadRewrite:
        async def before(self, call):
            return Rewrite(None)  # type: ignore[arg-type]

        async def after(self, call, result):
            return Pass()

    runner, search = _runner(_BrokenAfter())
    assert (await runner.call("assistant", "s1", "search_issues", {})).outcome == OUTCOME_RESULT_REFUSED
    assert search.ran_with == [{}]  # it ran; only its result was kept back
    for policy in (_Nonsense(), _BadRewrite()):
        runner, search = _runner(policy)
        assert (await runner.call("assistant", "s1", "search_issues", {})).outcome == OUTCOME_CALL_REFUSED
        assert search.ran_with == []


async def test_a_rewrite_note_rides_beside_the_tools_own_note_and_with_its_error() -> None:
    from crucible.tools.base import ToolError

    class _Says(_Search):
        name: ClassVar[str] = "search_issues"
        speaks_to_user: ClassVar[bool] = True

    class _Fails(_Search):
        name: ClassVar[str] = "search_issues"

        async def execute(self, ctx, args):
            raise ToolError("the query is malformed")

    class _Note:
        async def before(self, call):
            return Rewrite({**call.args, "limit": 5}, note="limited to five")

        async def after(self, call, result):
            return Pass()

    for tool, check in ((_Says(), "note"), (_Fails(), "error")):
        runner = ToolRunner(
            ToolRegistry((tool,)), directory=_Directory(), admins={},  # type: ignore[arg-type]
            allowlists={"assistant": frozenset({"search_issues"})}, call_policies=(_Note(),),
        )
        answer = await runner.call("assistant", "s1", "search_issues", {})
        if check == "note":
            assert answer.note.endswith("limited to five") and len(answer.note) > len("limited to five")
        else:
            assert "the query is malformed" in answer.error and "limited to five" in answer.error
