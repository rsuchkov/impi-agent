"""The ACP driver and the runtime's built-in calls, against the stand-in adapter
(``tests/fakes/acp_agent.py``): what a call says of itself (its kind, title
and files), the model's plan, the tools' output sent only when the turn asked
for it and never for the engine's own tools — and a built-in the profile asks
about put to a person (``BuiltinConfirmation``) before the permission is
answered."""

import asyncio
from pathlib import Path
from typing import Any

from crucible.interactions.builtin_gate import UNSHOWN_FILE_ROW, builtin_preview
from crucible.ports.agent.confirmation import BuiltinCall, ConfirmOutcome, FileChange
from crucible.ports.agent.events import (
    OUTPUT_DIFF,
    OUTPUT_TERMINAL,
    OUTPUT_TEXT,
    PlanEntry,
    PlanUpdated,
    ToolFinished,
    ToolOutput,
    ToolStarted,
)
from crucible.ports.agent.runtime import Deltas
from crucible.ports.chat.types import PreviewRow
from crucible.runtimes.acp.session import UNCONFIRMED_NOTES, requested_call
from tests.test_acp_codex_runtime import _codex_profile, _codex_runtime
from tests.test_acp_runtime import _noted, _profile, _runtime

TURN_BOUND_S = 30.0


class _Person:
    """A ``BuiltinConfirmation`` that answers as told and keeps what it was
    asked; ``delay`` stands for a person reading the card."""

    def __init__(self, *answers: ConfirmOutcome, delay: float = 0.0) -> None:
        self.asked: list[tuple[str, BuiltinCall, str]] = []
        self.withdrawn = 0
        self._answers = list(answers)
        self._delay = delay

    async def confirm(self, agent: str, call: BuiltinCall, *, runtime_session_id: str) -> ConfirmOutcome:
        self.asked.append((agent, call, runtime_session_id))
        try:
            await asyncio.sleep(self._delay)
        except asyncio.CancelledError:
            self.withdrawn += 1
            raise
        return self._answers.pop(0)


# --- what a call says of itself, the plan, the output ---------------------------------


async def test_a_built_in_call_says_its_kind_title_and_files_and_its_output_goes_out_when_asked(tmp_path: Path) -> None:
    runtime, _ = _runtime(tmp_path)
    events: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(
                _profile(tmp_path), "assistant--c1", "run output", on_event=events.append, deltas=Deltas(tool_output=True),
            )
    finally:
        await runtime.close()
    assert result.text == "done"
    started = {e.call_id: e for e in events if isinstance(e, ToolStarted)}
    assert (started["out-e"].kind, started["out-e"].title, started["out-e"].locations) == ("edit", "Edit a.txt", ("/w/a.txt",))
    assert (started["out-b"].kind, started["out-b"].title, started["out-b"].locations) == ("execute", "ls -1", ())
    # The engine's own tool: its caption says what it does, not the adapter's title.
    assert (started["out-m"].tool, started["out-m"].kind, started["out-m"].title) == ("whoami", "", "")
    outputs = [e for e in events if isinstance(e, ToolOutput)]
    # The diff the call came with and its update repeated goes once; the raw
    # output of a command is what it printed; the engine's tool sends none.
    assert [(o.call_id, o.tool, o.form, o.text, o.path, o.old, o.new) for o in outputs] == [
        ("out-e", "Edit", OUTPUT_DIFF, "", "/w/a.txt", "one\n", "two\n"),
        ("out-e", "Edit", OUTPUT_TEXT, "The file was updated.", "", None, ""),
        ("out-b", "Bash", OUTPUT_TERMINAL, "a.txt\nb.txt\n", "", None, ""),
    ]
    assert not any("secret" in o.text for o in outputs)
    # Each output comes before its call's end.
    order = [(type(e).__name__, getattr(e, "call_id", "")) for e in events if isinstance(e, (ToolOutput, ToolFinished))]
    assert order.index(("ToolOutput", "out-e")) < order.index(("ToolFinished", "out-e"))
    [plan] = [e for e in events if isinstance(e, PlanUpdated)]
    assert plan.entries == (PlanEntry("Read the file", "completed", "high"), PlanEntry("Change it", "in_progress", "medium"))


async def test_no_output_goes_out_for_a_turn_that_did_not_ask(tmp_path: Path) -> None:
    runtime, _ = _runtime(tmp_path)
    events: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(
                _profile(tmp_path), "assistant--c1", "run output", on_event=events.append, deltas=Deltas(text=True),
            )
    finally:
        await runtime.close()
    assert not [e for e in events if isinstance(e, ToolOutput)]
    # What the call is about still travels: it is not a result.
    assert [e.kind for e in events if isinstance(e, ToolStarted)] == ["edit", "execute", ""]
    assert [e for e in events if isinstance(e, PlanUpdated)]


# --- a built-in the profile asks about -------------------------------------------------


async def test_a_built_in_the_profile_asks_about_runs_on_a_persons_yes_and_not_on_their_no(tmp_path: Path) -> None:
    person = _Person(ConfirmOutcome.ALLOWED, ConfirmOutcome.DENIED)
    runtime, log = _runtime(tmp_path, builtin_confirmation=person)
    profile = _profile(tmp_path, tools=("bash", "read", "whoami"), builtins_to_confirm=("bash",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            ran = await runtime.run_stateful(profile, "assistant--c1", "run builtin Bash")
            refused = await runtime.run_stateful(profile, "assistant--c1", "run builtin Bash")
            unasked = await runtime.run_stateful(profile, "assistant--c1", "run builtin Read")
    finally:
        await runtime.close()
    assert (ran.text, refused.text, unasked.text) == ("ran Bash", "refused Bash", "ran Read")
    assert [e["outcome"].get("optionId") for e in _noted(log, "permission")] == ["allow-once", "reject-once", "allow-once"]
    # Asked twice, as the conversation, with the call as the runtime said it;
    # the built-in the profile does not ask about is answered from the allowlist.
    assert [(agent, call.tool, call.command, sid) for agent, call, sid in person.asked] == [
        ("assistant", "Bash", "ls", "assistant--c1"), ("assistant", "Bash", "ls", "assistant--c1"),
    ]


async def test_a_built_in_asked_about_is_never_allowed_always(tmp_path: Path) -> None:
    # The adapter offers no "allow once": a yes would have to be "always",
    # which the adapter would remember past every window — refused unasked.
    person = _Person(ConfirmOutcome.ALLOWED)
    runtime, log = _runtime(tmp_path, builtin_confirmation=person)
    profile = _profile(tmp_path, tools=("bash", "read"), builtins_to_confirm=("bash",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            refused = await runtime.run_stateful(profile, "assistant--c1", "run builtin-always Bash")
            # One the profile does not ask about is answered from the allowlist, as ever.
            allowed = await runtime.run_stateful(profile, "assistant--c1", "run builtin-always Read")
    finally:
        await runtime.close()
    assert (refused.text, allowed.text) == ("refused Bash", "ran Read") and person.asked == []
    assert [e["outcome"].get("optionId") for e in _noted(log, "permission")] == ["reject-once", "allow-always"]


async def test_a_built_in_outside_the_allowlist_is_refused_without_asking(tmp_path: Path) -> None:
    person = _Person(ConfirmOutcome.ALLOWED)
    runtime, log = _runtime(tmp_path, builtin_confirmation=person)
    # Narrowed away for this conversation: the allowlist is the boundary.
    profile = _profile(tmp_path, tools=("read",), builtins_to_confirm=("bash",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(profile, "assistant--c1", "run builtin Bash")
    finally:
        await runtime.close()
    assert result.text == "refused Bash" and person.asked == []
    assert [e["outcome"].get("optionId") for e in _noted(log, "permission")] == ["reject-once"]


async def test_with_nobody_to_ask_the_call_is_refused(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path, tools=("bash",), builtins_to_confirm=("bash",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(profile, "assistant--c1", "run builtin Bash")
            # A memoryless run has no conversation to ask in either.
            person = _Person(ConfirmOutcome.ALLOWED)
            (tmp_path / "other").mkdir()
            asking, asking_log = _runtime(tmp_path / "other", builtin_confirmation=person)
            try:
                once = await asking.run_stateless(_profile(tmp_path / "other", tools=("bash",), builtins_to_confirm=("bash",)), "run builtin Bash")
            finally:
                await asking.close()
    finally:
        await runtime.close()
    assert result.text == "refused Bash" and once.text == "refused Bash" and person.asked == []
    assert [e["outcome"].get("optionId") for e in _noted(log, "permission")] == ["reject-once"]
    assert [e["outcome"].get("optionId") for e in _noted(asking_log, "permission")] == ["reject-once"]


async def test_the_turns_clock_stands_while_the_person_reads_the_card(tmp_path: Path) -> None:
    person = _Person(ConfirmOutcome.ALLOWED, delay=1.5)
    runtime, _ = _runtime(tmp_path, builtin_confirmation=person)
    profile = _profile(tmp_path, tools=("bash",), builtins_to_confirm=("bash",), timeout=1.0)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(profile, "assistant--c1", "run builtin Bash")
    finally:
        await runtime.close()
    assert result.text == "ran Bash"


async def test_stopping_the_turn_withdraws_the_question_and_answers_the_request_as_cancelled(tmp_path: Path) -> None:
    person = _Person(ConfirmOutcome.ALLOWED, delay=60.0)
    runtime, log = _runtime(tmp_path, builtin_confirmation=person)
    profile = _profile(tmp_path, tools=("bash",), builtins_to_confirm=("bash",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            turn = asyncio.create_task(runtime.run_stateful(profile, "assistant--c1", "run builtin Bash"))
            while not person.asked:
                await asyncio.sleep(0.05)
            assert await runtime.cancel("assistant--c1") is True
            result = await turn
    finally:
        await runtime.close()
    assert person.withdrawn == 1
    assert [e["outcome"] for e in _noted(log, "permission")] == [{"outcome": "cancelled"}]
    assert result.text == "refused Bash"


async def test_a_codex_write_the_person_declines_ends_the_turn_saying_why(tmp_path: Path) -> None:
    person = _Person(ConfirmOutcome.ALLOWED, ConfirmOutcome.DENIED, ConfirmOutcome.UNANSWERED)
    runtime, log = _codex_runtime(tmp_path, builtin_confirmation=person)
    profile = _codex_profile(tmp_path, builtins_to_confirm=("edit",))
    work = tmp_path / "work"
    work.mkdir()
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            wrote = await runtime.run_stateful(profile, "assistant--c1", f"codex edit {work / 'a.txt'}")
            declined = await runtime.run_stateful(profile, "assistant--c1", f"codex edit {work / 'b.txt'}")
            unanswered = await runtime.run_stateful(profile, "assistant--c1", f"codex edit {work / 'c.txt'}")
    finally:
        await runtime.close()
    assert wrote.text == f"edited {work / 'a.txt'}" and (work / "a.txt").exists()
    assert not (work / "b.txt").exists() and declined.stop_reason == "cancelled"
    assert declined.text == UNCONFIRMED_NOTES[ConfirmOutcome.DENIED].format(title="Edit files")
    assert unanswered.text == UNCONFIRMED_NOTES[ConfirmOutcome.UNANSWERED].format(title="Edit files")
    assert [e["outcome"]["optionId"] for e in _noted(log, "permission")] == ["allow_once", "cancel", "cancel"]
    # The card's material: the change the call came with, though the request
    # itself carried only the kind, the title and the file.
    _, call, _ = person.asked[0]
    assert (call.tool, call.kind, call.title, call.locations) == ("apply_patch", "edit", "Edit files", (str(work / "a.txt"),))
    assert [(c.path, c.old, c.new) for c in call.changes] == [(str(work / "a.txt"), "before\n", "edited\n")]


async def test_a_codex_move_shows_both_files_though_its_diff_names_one(tmp_path: Path) -> None:
    person = _Person(ConfirmOutcome.ALLOWED)
    runtime, _ = _codex_runtime(tmp_path, builtin_confirmation=person)
    work = tmp_path / "work"
    work.mkdir()
    source, target = work / "old.txt", work / "new.txt"
    source.write_text("kept\n")
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(
                _codex_profile(tmp_path, builtins_to_confirm=("edit",)), "assistant--c1", f"codex move {source} {target}",
            )
    finally:
        await runtime.close()
    assert result.text == f"moved {source}" and target.read_text() == "kept\n"
    _, call, _ = person.asked[0]
    assert call.locations == (str(source), str(target)) and [c.path for c in call.changes] == [str(target)]
    preview = builtin_preview(call)
    assert preview is not None and preview.danger is True
    assert preview.rows == (PreviewRow("File", str(target)), PreviewRow(UNSHOWN_FILE_ROW, str(source)))


async def test_a_write_refused_whatever_the_allowlist_is_refused_without_asking(tmp_path: Path) -> None:
    person = _Person(ConfirmOutcome.ALLOWED)
    runtime, log = _codex_runtime(tmp_path, builtin_confirmation=person)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            # A write that names no file it touches: refused before anybody is asked.
            result = await runtime.run_stateful(_codex_profile(tmp_path, builtins_to_confirm=("edit",)), "assistant--c1", "codex edit-unnamed")
    finally:
        await runtime.close()
    assert person.asked == [] and result.stop_reason == "cancelled"
    assert [e["outcome"]["optionId"] for e in _noted(log, "permission")] == ["cancel"]


async def test_a_codex_subagents_write_is_asked_about_the_same_way(tmp_path: Path) -> None:
    person = _Person(ConfirmOutcome.DENIED)
    runtime, log = _codex_runtime(tmp_path, builtin_confirmation=person)
    profile = _codex_profile(tmp_path, builtins_to_confirm=("edit",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(profile, "assistant--c1", f"codex child edit {tmp_path / 'a.txt'}")
    finally:
        await runtime.close()
    # Asked as the conversation; the subagent's refusal leaves the turn going.
    assert result.text == "child: refused" and [sid for _, _, sid in person.asked] == ["assistant--c1"]
    assert [e["outcome"]["optionId"] for e in _noted(log, "permission")] == ["cancel"]


def test_an_edit_of_every_occurrence_is_told_as_one() -> None:
    call = requested_call("Edit", {
        "rawInput": {"file_path": "/w/a.txt", "old_string": "x", "new_string": "y", "replace_all": True},
        "content": [{"type": "diff", "path": "/w/a.txt", "oldText": "x", "newText": "y"}],
    })
    assert call.changes == (FileChange("/w/a.txt", "x", "y", every_occurrence=True),)
    once = requested_call("Edit", {"rawInput": {"replace_all": False}, "content": [{"type": "diff", "path": "/w/a.txt", "oldText": "x", "newText": "y"}]})
    assert once.changes == (FileChange("/w/a.txt", "x", "y"),)
