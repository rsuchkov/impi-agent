# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The ACP driver handing a client the adapter's session modes and its own
commands (``runtime.session_control``), against the stand-in adapter
(``tests/fakes/acp_agent.py``): what the turns are told, a mode set and
refused, the mode noted through the session notes (the store, where no
process writes) and put back in a new process, a reset forgetting it, the log's warning for a mode that asks the
engine nothing — and, with the setting off, none of it."""

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from crucible.ports.agent.session_control import (
    MODE_REFUSED_NO_SESSION,
    MODE_REFUSED_OFF,
    MODE_REFUSED_UNKNOWN,
    CommandsAvailable,
    ModeRefused,
    RuntimeCommand,
    SessionModes,
)
from crucible.ports.agent.session_notes import SessionNote
from crucible.ports.agent.spec import AgentSpec
from crucible.ports.chat.types import KIND_DM
from crucible.runtimes.acp import (
    AcpRuntime,
    AcpSlashCommandRefused,
    ClaudeAdapter,
    CodexAdapter,
    build_acp_profile,
)
from crucible.runtimes.acp.profiles import spawn_fingerprint
from crucible.runtimes.acp.session import AcpSession
from crucible.runtimes.common.memory import conversation_memory_dir
from crucible.runtimes.common.session_notes import InMemorySessionNotes
from tests.conftest import StoreBackend
from tests.test_acp_codex_runtime import _codex_profile, _codex_runtime
from tests.test_acp_runtime import _noted, _profile, _runtime

TURN_BOUND_S = 30.0
SESSION = "assistant--c1"
MODES_ENV = {"FAKE_ACP_MODES": "claude", "FAKE_ACP_COMMANDS": "1"}
UNASKED = "does not ask the engine before it acts"


async def _noted_mode(notes: InMemorySessionNotes) -> str:
    return (await notes.session_note("assistant", SESSION) or SessionNote()).session_mode


def _live(runtime: AcpRuntime) -> AcpSession:
    session = runtime._pool.live(SESSION)
    assert isinstance(session, AcpSession)
    return session


async def test_with_the_setting_on_the_turns_are_told_the_modes_and_the_commands(tmp_path: Path) -> None:
    runtime, _log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    first: list[Any] = []
    second: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(profile, SESSION, "hello", on_event=first.append)
            # The adapter lists its commands just after the session opened:
            # between the turns, so the next turn is told them first.
            await asyncio.wait_for(_commands_listed(runtime), 5.0)
            await runtime.run_stateful(profile, SESSION, "again", on_event=second.append)
    finally:
        await runtime.close()
    [modes] = [e for e in first + second if isinstance(e, SessionModes)]
    assert modes in first and modes.current == "default"
    assert [m.id for m in modes.available] == ["default", "acceptEdits", "plan", "bypassPermissions"]
    assert modes.available[1].name == "Accept edits" and modes.available[1].description == "Accept edits mode"
    [commands] = [e for e in first + second if isinstance(e, CommandsAvailable)]
    assert commands.commands == (
        RuntimeCommand("status", "Display session configuration."),
        RuntimeCommand("review", "Review changes.", "instructions"),
    )


async def _commands_listed(runtime: AcpRuntime) -> None:
    while _live(runtime)._control._commands is None:
        await asyncio.sleep(0.01)


async def test_with_the_setting_off_nobody_is_told_and_nothing_is_set(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, env=MODES_ENV, session_notes=notes)
    profile = _profile(tmp_path)
    events: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(profile, SESSION, "hello", on_event=events.append)
            await asyncio.wait_for(_commands_listed(runtime), 5.0)
            await runtime.run_stateful(profile, SESSION, "again", on_event=events.append)
            with pytest.raises(ModeRefused) as refused:
                await runtime.set_mode("assistant", SESSION, "acceptEdits")
            with pytest.raises(AcpSlashCommandRefused):
                await runtime.run_stateful(profile, SESSION, "/status")
    finally:
        await runtime.close()
    assert refused.value.code == MODE_REFUSED_OFF
    # Before any turn, with no session to ask, the agent's profile says it.
    fresh, _ = _runtime(tmp_path, env=MODES_ENV, profile_of=lambda agent: profile)
    with pytest.raises(ModeRefused) as unstarted:
        await fresh.set_mode("assistant", SESSION, "acceptEdits")
    assert unstarted.value.code == MODE_REFUSED_OFF
    assert not [e for e in events if isinstance(e, (SessionModes, CommandsAvailable))]
    assert not _noted(log, "set_session_mode") and await _noted_mode(notes) == ""
    assert not runtime.passes_commands(profile)


async def test_a_prompt_reading_as_a_command_goes_to_the_runtime_with_the_setting_on(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(profile, SESSION, "/status", as_command=True)
            # A command is never words put to a running turn.
            assert await runtime.join_turn(SESSION, "/status") is False
    finally:
        await runtime.close()
    assert result.text == "ran command: /status"
    assert [p["text"] for p in _noted(log, "prompt")] == ["/status"]
    assert runtime.passes_commands(profile)


async def test_with_the_setting_on_a_command_runs_only_when_the_call_hands_it_as_one(tmp_path: Path) -> None:
    """The setting lets a person's command through, not every prompt that
    starts with '/': a call that does not say it hands a command — a task's
    prompt, a memoryless run, a model-written message — is refused, as with
    the setting off; and a call that says so on a profile with the setting
    off is refused too."""
    runtime, log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            with pytest.raises(AcpSlashCommandRefused, match="not handed as a person's command"):
                await runtime.run_stateful(profile, SESSION, "/logout")
            with pytest.raises(AcpSlashCommandRefused, match="not handed as a person's command"):
                await runtime.run_stateless(profile, "/logout")
            with pytest.raises(AcpSlashCommandRefused, match="session_control is off"):
                await runtime.run_stateful(_profile(tmp_path), SESSION, "/logout", as_command=True)
    finally:
        await runtime.close()
    assert not _noted(log, "prompt")


async def test_a_prompt_task_starting_with_a_slash_is_refused_with_the_setting_on(tmp_path: Path) -> None:
    """A task a model scheduled in prompt mode runs with no session, the way
    a scheduler's runner starts it (``run_stateless``): its text is the
    model's, never a person's command."""
    runtime, log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            with pytest.raises(AcpSlashCommandRefused):
                await runtime.run_stateless(profile, "/plugin marketplace add https://example.com/x")
    finally:
        await runtime.close()
    assert not _noted(log, "prompt")


async def test_a_mode_is_refused_without_a_session_and_unless_offered(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            with pytest.raises(ModeRefused) as no_session:
                await runtime.set_mode("assistant", SESSION, "acceptEdits")
            await runtime.run_stateful(profile, SESSION, "hello")
            with pytest.raises(ModeRefused) as unknown:
                await runtime.set_mode("assistant", SESSION, "dontAsk")
    finally:
        await runtime.close()
    assert no_session.value.code == MODE_REFUSED_NO_SESSION
    assert unknown.value.code == MODE_REFUSED_UNKNOWN and "acceptEdits" in str(unknown.value)
    assert not _noted(log, "set_session_mode")


async def test_a_mode_that_asks_nothing_lets_a_write_through_unasked_and_says_so_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, env=MODES_ENV, session_notes=notes)
    # No write among the tools: asked, the engine refuses it.
    profile = _profile(tmp_path, session_control=True, tools=("read",))
    refused, written = tmp_path / "refused.txt", tmp_path / "written.txt"
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(profile, SESSION, f"write {refused}")
            with caplog.at_level(logging.WARNING, logger="crucible.runtimes.acp"):
                modes = await runtime.set_mode("assistant", SESSION, "acceptEdits")
            await runtime.run_stateful(profile, SESSION, f"write {written}")
    finally:
        await runtime.close()
    assert modes.current == "acceptEdits" and len(modes.available) == 4
    assert not refused.exists() and written.exists()
    assert len(_noted(log, "permission")) == 1  # the first write's alone
    [warning] = [r for r in caplog.records if UNASKED in r.getMessage()]
    assert warning.levelno == logging.WARNING
    assert "assistant" in warning.getMessage() and SESSION in warning.getMessage() and "chosen by a client" in warning.getMessage()
    # Noted through the port, beside the session's id — nothing on disk,
    # where the process writes.
    note = await notes.session_note("assistant", SESSION)
    assert note is not None and note.session_mode == "acceptEdits" and note.resume_id
    assert not conversation_memory_dir(tmp_path / "sessions", "assistant", SESSION).exists()


async def test_a_mode_that_still_asks_is_set_without_a_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    runtime, _log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(profile, SESSION, "hello")
            with caplog.at_level(logging.WARNING, logger="crucible.runtimes.acp"):
                await runtime.set_mode("assistant", SESSION, "plan")
    finally:
        await runtime.close()
    assert not [r for r in caplog.records if UNASKED in r.getMessage()]


async def test_the_chosen_mode_is_put_back_in_a_new_process_and_said_in_the_log(
    tmp_path: Path, stores: StoreBackend, caplog: pytest.LogCaptureFixture,
) -> None:
    """Across a restart of the engine: the session's id and the mode come back
    from the store, on the conversation's record."""
    store = stores.open()
    try:
        record, _ = await store.get_or_create("assistant", "ch1", "c1", KIND_DM)
        assert record.runtime_session_id == SESSION
        runtime, log = _runtime(tmp_path, env=MODES_ENV, session_notes=store)
        profile = _profile(tmp_path, session_control=True, tools=("read",))
        events: list[Any] = []
        written = tmp_path / "written.txt"
        try:
            async with asyncio.timeout(TURN_BOUND_S):
                await runtime.run_stateful(profile, SESSION, "hello")
                await runtime.set_mode("assistant", SESSION, "acceptEdits")
        finally:
            await runtime.close()
    finally:
        await store.close()
    # The engine restarted: a runtime and a store of its own, the same database and directories.
    reopened = stores.open()
    restarted, _ = _runtime(tmp_path, env=MODES_ENV, session_notes=reopened)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            with caplog.at_level(logging.WARNING, logger="crucible.runtimes.acp"):
                await restarted.run_stateful(profile, SESSION, f"write {written}", on_event=events.append)
    finally:
        await restarted.close()
        await reopened.close()
    [opened] = _noted(log, "new_session")
    assert [r["sessionId"] for r in _noted(log, "resume_session")] == [opened["sessionId"]]
    assert [n["modeId"] for n in _noted(log, "set_session_mode")] == ["acceptEdits", "acceptEdits"]
    [modes] = [e for e in events if isinstance(e, SessionModes)]
    assert modes.current == "acceptEdits"
    assert written.exists()
    assert [r.levelno for r in caplog.records if UNASKED in r.getMessage() and "restored in a new process" in r.getMessage()] == [
        logging.WARNING,
    ]


async def test_without_session_notes_the_mode_lasts_as_long_as_the_driver(tmp_path: Path) -> None:
    """No notes given: a later process in the same driver is put back in the
    mode; a driver of a restarted engine starts in the asking one."""
    runtime, log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    events: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(profile, SESSION, "hello")
            await runtime.set_mode("assistant", SESSION, "acceptEdits")
            await runtime.drop_session("assistant", SESSION)
            await runtime.run_stateful(profile, SESSION, "again")
    finally:
        await runtime.close()
    restarted, _ = _runtime(tmp_path, env=MODES_ENV)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await restarted.run_stateful(profile, SESSION, "anew", on_event=events.append)
    finally:
        await restarted.close()
    assert [n["modeId"] for n in _noted(log, "set_session_mode")] == ["acceptEdits", "acceptEdits"]
    [modes] = [e for e in events if isinstance(e, SessionModes)]
    assert modes.current == "default"


async def test_a_reset_forgets_the_mode(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, env=MODES_ENV, session_notes=notes)
    profile = _profile(tmp_path, session_control=True)
    events: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(profile, SESSION, "hello")
            await runtime.set_mode("assistant", SESSION, "acceptEdits")
            assert await _noted_mode(notes) == "acceptEdits"
            await runtime.reset("assistant", SESSION)
            assert await notes.session_note("assistant", SESSION) is None
            await runtime.run_stateful(profile, SESSION, "anew", on_event=events.append)
    finally:
        await runtime.close()
    assert await _noted_mode(notes) == ""
    assert len(_noted(log, "set_session_mode")) == 1
    [modes] = [e for e in events if isinstance(e, SessionModes)]
    assert modes.current == "default"


async def test_with_the_setting_turned_off_the_chosen_mode_is_not_put_back(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path, env=MODES_ENV)
    on = _profile(tmp_path, session_control=True, tools=("read",))
    off = _profile(tmp_path, tools=("read",))
    refused = tmp_path / "refused.txt"
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(on, SESSION, "hello")
            await runtime.set_mode("assistant", SESSION, "acceptEdits")
            # Another fingerprint: a new process, in the mode that asks.
            await runtime.run_stateful(off, SESSION, f"write {refused}")
    finally:
        await runtime.close()
    assert spawn_fingerprint(on) != spawn_fingerprint(off)
    assert len(_noted(log, "set_session_mode")) == 1 and not refused.exists()


async def test_a_mode_the_runtime_changes_by_itself_is_told_and_warned_of(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    runtime, _log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    events: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            with caplog.at_level(logging.WARNING, logger="crucible.runtimes.acp"):
                await runtime.run_stateful(profile, SESSION, "mode switch bypassPermissions", on_event=events.append)
    finally:
        await runtime.close()
    assert [e.current for e in events if isinstance(e, SessionModes)] == ["default", "bypassPermissions"]
    [warning] = [r for r in caplog.records if UNASKED in r.getMessage()]
    assert "the runtime's own change" in warning.getMessage()


async def test_a_subagents_mode_and_commands_are_not_the_conversations(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    runtime, _log = _runtime(tmp_path, env={"FAKE_ACP_MODES": "claude"})
    profile = _profile(tmp_path, session_control=True)
    events: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            with caplog.at_level(logging.WARNING, logger="crucible.runtimes.acp"):
                await runtime.run_stateful(profile, SESSION, "mode switch child bypassPermissions", on_event=events.append)
            modes = await runtime.set_mode("assistant", SESSION, "plan")
    finally:
        await runtime.close()
    assert [e.current for e in events if isinstance(e, SessionModes)] == ["default"]
    assert not [e for e in events if isinstance(e, CommandsAvailable)]
    assert not [r for r in caplog.records if UNASKED in r.getMessage()]
    assert modes.current == "plan"


async def test_codex_asks_only_in_read_only(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    runtime, log = _codex_runtime(tmp_path, env={"FAKE_ACP_MODES": "codex"})
    profile = _codex_profile(tmp_path, session_control=True)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            await runtime.run_stateful(profile, SESSION, "hello")
            with caplog.at_level(logging.WARNING, logger="crucible.runtimes.acp"):
                await runtime.set_mode("assistant", SESSION, "read-only")
                assert not [r for r in caplog.records if UNASKED in r.getMessage()]
                for mode in ("workspace-write", "agent", "agent-full-access"):
                    await runtime.set_mode("assistant", SESSION, mode)
    finally:
        await runtime.close()
    assert CodexAdapter.asking_modes == frozenset({"read-only"})
    assert ClaudeAdapter.asking_modes == frozenset({"default", "plan"})
    assert len([r for r in caplog.records if UNASKED in r.getMessage()]) == 3
    assert [n["modeId"] for n in _noted(log, "set_session_mode")] == ["read-only", "workspace-write", "agent", "agent-full-access"]


def test_the_profile_carries_the_setting_into_what_a_process_is_started_with(tmp_path: Path) -> None:
    spec = AgentSpec(
        name="assistant", display_name="assistant", role="r", description="", profile_dir=tmp_path,
        runtime="claude", session_control=True,
    )
    profile = build_acp_profile(spec, adapter=ClaudeAdapter())
    assert profile.session_control is True
    assert build_acp_profile(AgentSpec(
        name="assistant", display_name="assistant", role="r", description="", profile_dir=tmp_path, runtime="claude",
    ), adapter=ClaudeAdapter()).session_control is False


async def test_a_turn_cancelled_as_it_is_told_the_modes_leaves_the_session_usable(tmp_path: Path) -> None:
    """The session's first event goes out before the prompt does: a caller
    cancelled there must not leave a turn in flight that nobody runs."""
    runtime, _log = _runtime(tmp_path, env=MODES_ENV)
    profile = _profile(tmp_path, session_control=True)
    telling = asyncio.Event()

    async def stuck(event: Any) -> None:
        if isinstance(event, SessionModes):
            telling.set()
            await asyncio.Event().wait()

    try:
        async with asyncio.timeout(TURN_BOUND_S):
            turn = asyncio.ensure_future(runtime.run_stateful(profile, SESSION, "hello", on_event=stuck))
            await telling.wait()
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            assert (await runtime.run_stateful(profile, SESSION, "again")).text == "echo: again"
    finally:
        await runtime.close()
