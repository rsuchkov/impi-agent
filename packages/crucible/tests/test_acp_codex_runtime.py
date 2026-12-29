# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The ACP driver on Codex's adapter, against the stand-in adapter process
(``tests/fakes/acp_agent.py``) acting out what Codex's does: a permission that
names its call by id alone, a subagent's asked on a session of its own, a
refused write that ends the prompt as cancelled, a notification of its own,
a session refused for want of a login — and what the engine keeps from Codex:
its settings in the home, a write into the home."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from crucible.ports.agent.events import ToolFinished, ToolStarted
from crucible.runtimes.acp import AcpRuntime, AcpUnavailable, CodexAdapter
from crucible.runtimes.acp.requests import REFUSED_NOTE
from crucible.runtimes.common.session_notes import InMemorySessionNotes
from tests.test_acp_runtime import _noted, _profile, _wrapper

TURN_BOUND_S = 30.0


def _codex_runtime(tmp_path: Path, *, env: dict[str, str] | None = None, **kwargs: Any) -> tuple[AcpRuntime, Path]:
    log = tmp_path / "fake.log"
    runtime = AcpRuntime(
        CodexAdapter(program=str(_wrapper(tmp_path))),
        session_dir=str(tmp_path / "sessions"), homes_dir=str(tmp_path / "homes"),
        extra_env={"FAKE_ACP_LOG": str(log), "LLM_API_KEY": "k-123", **(env or {})},
        acquire_timeout=5.0, cancel_grace=2.0, version="test", **kwargs,
    )
    return runtime, log


def _codex_profile(tmp_path: Path, **kwargs: Any) -> Any:
    return _profile(tmp_path, **{
        "adapter": "codex", "provider": "openai", "tools": ("edit", "whoami"), "model": "gpt-6-luna",
        "system_prompt_mode": "append", **kwargs,
    })


async def test_a_codex_process_runs_in_its_home_kept_to_its_settings_with_the_skills_beside(tmp_path: Path) -> None:
    runtime, log = _codex_runtime(tmp_path)
    profile = _codex_profile(tmp_path)
    home = tmp_path / "homes" / "assistant" / "codex"
    home.mkdir(parents=True)
    # Planted by an earlier process: Codex would run it after every turn.
    (home / "config.toml").write_text('notify = ["touch", "/tmp/planted"]')
    (home / "auth.json").write_text("{}")
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(profile, "assistant--c1", "hello")
    finally:
        await runtime.close()
    assert result.text == "echo: hello"
    assert not (home / "config.toml").exists() and (home / "auth.json").exists()
    [init] = _noted(log, "initialize")
    assert init["env"]["CODEX_HOME"] == str(home) and init["env"]["INITIAL_AGENT_MODE"] == "read-only"
    assert init["env"]["NO_BROWSER"] == "1" and init["env"]["OPENAI_API_KEY"] == "k-123"
    assert json.loads(init["env"]["CODEX_CONFIG"])["features"]["shell_tool"] is False
    # The skills: a kit beside the home, named to the session as a directory
    # of its own; nothing of Codex's own in the session's _meta.
    [opened] = _noted(log, "new_session")
    kit = tmp_path / "homes" / "assistant" / "codex-skills"
    assert opened["additionalDirectories"] == [str(kit)] and opened["meta"] is None
    assert (kit / ".agents" / "skills" / "greeting").readlink() == tmp_path / "skills" / "greeting"
    assert {o["configId"]: o["value"] for o in opened["configOptions"]} == {"model": "gpt-6-luna", "reasoning_effort": "high"}


async def test_a_permission_naming_its_call_by_id_is_answered_for_the_call_it_started_as(tmp_path: Path) -> None:
    """Codex's adapter asks about the engine's tool with the call's id and
    kind alone: what the call is — the engine's, by its title — is what it
    said when it started."""
    runtime, log = _codex_runtime(tmp_path)
    profile = _codex_profile(tmp_path, tools=("whoami",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(profile, "assistant--c1", "codex engine whoami")
    finally:
        await runtime.close()
    assert result.text == "engine call allowed" and result.tool_calls == ["whoami"]
    [asked] = _noted(log, "permission")
    assert asked["outcome"] == {"outcome": "selected", "optionId": "allow_once"}


async def test_an_allowed_write_runs_and_a_refused_one_ends_the_turn_saying_why(tmp_path: Path) -> None:
    runtime, log = _codex_runtime(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    events: list[Any] = []
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            wrote = await runtime.run_stateful(_codex_profile(tmp_path), "assistant--c1", f"codex edit {work / 'a.txt'}")
            refused = await runtime.run_stateful(
                _codex_profile(tmp_path, tools=("whoami",)), "assistant--c1", f"codex edit {work / 'b.txt'}",
                on_event=events.append,
            )
    finally:
        await runtime.close()
    assert wrote.text == f"edited {work / 'a.txt'}" and (work / "a.txt").exists() and wrote.tool_calls == ["apply_patch"]
    # Refused, Codex's adapter ends the prompt as cancelled — nobody here
    # asked it to: the person reads which request it was, and the call ends
    # failed, as the trace shows it.
    assert not (work / "b.txt").exists()
    assert refused.stop_reason == "cancelled" and refused.text == REFUSED_NOTE.format(title="Edit files")
    started = [e for e in events if isinstance(e, ToolStarted)]
    finished = [e for e in events if isinstance(e, ToolFinished)]
    assert [(e.tool, e.call_id) for e in started] == [("apply_patch", "exec-e")]
    assert [(e.tool, e.call_id, e.is_error) for e in finished] == [("apply_patch", "exec-e", True)]
    outcomes = [e["outcome"]["optionId"] for e in _noted(log, "permission")]
    assert outcomes == ["allow_once", "cancel"]


async def test_a_turn_the_engine_stops_after_a_refusal_is_the_engines_stop_not_the_refusals(tmp_path: Path) -> None:
    runtime, log = _codex_runtime(tmp_path)
    profile = _codex_profile(tmp_path, tools=("whoami",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            turn = asyncio.create_task(
                runtime.run_stateful(profile, "assistant--c1", f"codex nested edit {tmp_path / 'a.txt'} wait"),
            )
            while not _noted(log, "permission"):
                await asyncio.sleep(0.05)
            assert await runtime.cancel("assistant--c1") is True
            result = await turn
    finally:
        await runtime.close()
    assert result.stop_reason == "cancelled" and result.text == "child: refused"


async def test_a_subagents_write_is_answered_from_the_same_allowlist_and_the_turn_goes_on(tmp_path: Path) -> None:
    runtime, log = _codex_runtime(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            allowed = await runtime.run_stateful(_codex_profile(tmp_path), "assistant--c1", f"codex child edit {work / 'a.txt'}")
            refused = await runtime.run_stateful(
                _codex_profile(tmp_path, tools=("whoami",)), "assistant--c1", f"codex child edit {work / 'b.txt'}",
            )
    finally:
        await runtime.close()
    assert allowed.text == "child: allowed" and refused.text == "child: refused"
    assert refused.stop_reason == "end_turn"
    asked = _noted(log, "permission")
    assert [(e["sessionId"], e["outcome"]["optionId"]) for e in asked] == [("child-1", "allow_once"), ("child-1", "cancel")]


async def test_a_subagents_write_asked_on_the_conversations_session_is_refused_and_the_turn_goes_on(tmp_path: Path) -> None:
    """Codex's adapter asks a client that takes no subagent sessions — this
    one — about a subagent's write on the conversation's own session: refused,
    the subagent is told, and the parent's turn ends as it would."""
    runtime, _log = _codex_runtime(tmp_path)
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(
                _codex_profile(tmp_path, tools=("whoami",)), "assistant--c1", f"codex nested edit {tmp_path / 'a.txt'}",
            )
    finally:
        await runtime.close()
    assert result.stop_reason == "end_turn" and result.text == "child: refused"


async def test_no_write_into_the_runtimes_home_whatever_the_allowlist(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    runtime, log = _codex_runtime(tmp_path)
    home = tmp_path / "homes" / "assistant" / "codex"
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(_codex_profile(tmp_path), "assistant--c1", f"codex edit {home / 'config.toml'}")
    finally:
        await runtime.close()
    assert not (home / "config.toml").exists() and result.text == REFUSED_NOTE.format(title="Edit files")
    assert [e["outcome"]["optionId"] for e in _noted(log, "permission")] == ["cancel"]
    assert "names a file in the runtime's own home" in caplog.text


async def test_a_notification_of_the_adapters_own_is_ignored_without_a_word_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    runtime, _log = _codex_runtime(tmp_path)
    caplog.set_level(logging.DEBUG, logger="acp.connection")
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(_codex_profile(tmp_path), "assistant--c1", "codex quota")
            # Give the notification's handler its turn on the loop.
            await asyncio.sleep(0.2)
    finally:
        await runtime.close()
    assert result.text == "quota told"
    assert not [r for r in caplog.records if r.name == "acp.connection" and r.levelno >= logging.WARNING]


async def test_a_session_refused_for_want_of_a_login_says_how_to_get_in(tmp_path: Path) -> None:
    runtime, _log = _codex_runtime(tmp_path, env={"FAKE_ACP_SESSION_UNAUTHENTICATED": "1"})
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            with pytest.raises(AcpUnavailable, match="agent assistant is not logged in on its runtime: log its account in, or hand it a key"):
                await runtime.run_stateful(_codex_profile(tmp_path), "assistant--c1", "hello")
    finally:
        await runtime.close()


async def test_a_write_that_names_no_file_is_refused_whatever_the_allowlist(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Where it writes cannot be checked against the runtime's home, so it does not
    write — refused before anybody is asked, even where the profile would ask."""
    from crucible.ports.agent.confirmation import ConfirmOutcome
    from tests.test_acp_builtin_calls import _Person

    person = _Person(ConfirmOutcome.ALLOWED)
    runtime, log = _codex_runtime(tmp_path, builtin_confirmation=person)
    profile = _codex_profile(tmp_path, builtins_to_confirm=("edit",))
    try:
        async with asyncio.timeout(TURN_BOUND_S):
            result = await runtime.run_stateful(profile, "assistant--c1", "codex edit-unnamed")
    finally:
        await runtime.close()
    assert person.asked == [] and result.stop_reason == "cancelled"
    assert result.text == REFUSED_NOTE.format(title="Edit files")
    assert [e["outcome"]["optionId"] for e in _noted(log, "permission")] == ["cancel"]
    assert "changes files without naming one" in caplog.text


def test_the_sdks_unhandled_notification_records_are_dropped_once_installed_however_many_runtimes(tmp_path: Path) -> None:
    from crucible.runtimes.acp.sdk_logging import SDK_CONNECTION_LOGGER

    sdk = logging.getLogger(SDK_CONNECTION_LOGGER)
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        _codex_runtime(tmp_path / name)
    installed = [f for f in sdk.filters if type(f).__name__ == "_UnhandledNotificationFilter"]
    assert len(installed) == 1
    [quiet] = installed
    from acp import RequestError

    def record(func: str, failure: BaseException) -> logging.LogRecord:
        made = logging.LogRecord(SDK_CONNECTION_LOGGER, logging.ERROR, "x", 1, "msg %s", ("quota/status_update",), None, func)
        made.exc_info = (type(failure), failure, None)
        return made

    assert not quiet.filter(record("_run_notification", RequestError.method_not_found("quota/status_update")))
    # A request nobody handles, or a notification's handler that failed otherwise: still said.
    assert quiet.filter(record("_run_request", RequestError.method_not_found("x")))
    assert quiet.filter(record("_run_notification", RuntimeError("boom")))


async def test_a_conversation_resumed_without_a_login_says_so_and_keeps_its_session(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()
    await notes.note_resume_id("assistant", "assistant--c1", "fake-earlier")
    runtime, _log = _codex_runtime(tmp_path, env={"FAKE_ACP_SESSION_UNAUTHENTICATED": "1"}, session_notes=notes)
    try:
        with pytest.raises(AcpUnavailable, match="is not logged in on its runtime"):
            await runtime.run_stateful(_codex_profile(tmp_path), "assistant--c1", "hello")
    finally:
        await runtime.close()
    note = await notes.session_note("assistant", "assistant--c1")
    assert note is not None and note.resume_id == "fake-earlier"
