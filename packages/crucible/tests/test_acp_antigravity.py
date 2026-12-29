# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The ACP driver on Antigravity: the agent laid out as files, the session
opened away from the project, a conversation carried on in a copy, and the
runtime's own agent never run in place of the engine's."""

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from crucible.interactions.builtin_gate import builtin_preview
from crucible.ports.agent.spec import AgentSpec
from crucible.ports.tool_service import ToolDoor
from crucible.runtimes.acp import (
    AcpError,
    AcpProfile,
    AcpRuntime,
    AcpUnavailable,
    AntigravityAdapter,
    ClaudeAdapter,
    CodexAdapter,
)
from crucible.runtimes.acp.adapters import antigravity
from crucible.runtimes.acp.permissions import is_engine_tool, tool_name
from crucible.runtimes.acp.profiles import refusals
from crucible.runtimes.acp.requests import requested_call
from crucible.runtimes.common.session_notes import InMemorySessionNotes
from crucible.testing.waiting import wait_until

FAKE = Path(__file__).parent / "fakes" / "acp_agent.py"
_SPEC: dict[str, Any] = dict(
    name="assistant", display_name="Assistant", role="helper", description="helps",
    profile_dir=Path("/agents/assistant"), timeout=10.0,
)
SESSION = "0fdf9c41-d167-4c32-aa04-7d41f6b34c57"


def _program(tmp_path: Path) -> str:
    program = tmp_path / "bin" / "agy"
    program.parent.mkdir(exist_ok=True)
    program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n', encoding="utf-8")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    return str(program)


def _runtime(tmp_path: Path, *, agent: str = "given", env: dict[str, str] | None = None, **kwargs: Any) -> tuple[AcpRuntime, Path]:
    log = tmp_path / "fake.log"
    runtime = AcpRuntime(
        AntigravityAdapter(program=_program(tmp_path)),
        session_dir=str(tmp_path / "sessions"), homes_dir=str(tmp_path / "homes"),
        extra_env={"FAKE_ACP_LOG": str(log), "FAKE_ACP_ANTIGRAVITY": agent, **(env or {})},
        acquire_timeout=5.0, cancel_grace=2.0, version="test", **kwargs,
    )
    return runtime, log


def _skill(tmp_path: Path) -> str:
    skill = tmp_path / "skills" / "greeting"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text("---\nname: greeting\ndescription: How to\n  greet.\n---\nSay hi.\n", encoding="utf-8")
    return str(skill)


def _profile(tmp_path: Path, **kwargs: Any) -> AcpProfile:
    config_dir = tmp_path / "agents" / "assistant"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "SYSTEM.md").write_text("You are the assistant.\n", encoding="utf-8")
    fields: dict[str, Any] = dict(
        name="assistant", config_dir=config_dir, adapter="antigravity", provider="google", timeout=10.0,
        tools=("read", "write", "whoami"), skills=(_skill(tmp_path),),
    )
    return AcpProfile(**{**fields, **kwargs})


def _noted(log: Path, kind: str) -> list[dict[str, Any]]:
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()] if log.exists() else []
    return [entry for entry in entries if entry["kind"] == kind]


def _definition(tmp_path: Path, name: str) -> tuple[dict[str, Any], str]:
    path = tmp_path / "homes" / "assistant" / "antigravity-skills" / ".agents" / "agents" / f"{name}.md"
    _, front, body = path.read_text(encoding="utf-8").split("---\n", 2)
    return yaml.safe_load(front), body


async def test_the_agent_is_laid_out_as_files_and_its_session_opened_beside_them(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path, env={"LLM_API_KEY": "k-1"})
    profile = _profile(
        tmp_path, model="gemini-pro", thinking="low", tool_door=ToolDoor(url="http://127.0.0.1:8422", token="tok"),
    )
    project = tmp_path / "project"
    project.mkdir()
    try:
        result = await runtime.run_stateful(profile, "assistant--c1", "hello", cwd=str(project))
    finally:
        await runtime.close()
    assert result.text == "echo: hello"
    kit = tmp_path / "homes" / "assistant" / "antigravity-skills"
    [init] = _noted(log, "initialize")
    assert init["cwd"] == str(kit) and init["argv"][:3] == ["acp", "--disable-telemetry", "--agent"]
    assert (kit / ".git" / "HEAD").is_file()  # a repository of its own: the search for a project's hooks ends here
    front, body = _definition(tmp_path, init["argv"][3])
    assert front["tools"] == ["read_file", "write_file"] and front["excludeDefaultComponents"] is True
    assert front["mainAgent"] is True and front["subagent"] is False
    assert body.startswith("You are the assistant.") and f"Your working directory is {project}." in body
    assert f"- greeting ({tmp_path / 'skills' / 'greeting' / 'SKILL.md'}): How to greet." in body
    home = tmp_path / "homes" / "assistant" / "antigravity"
    assert init["env"]["HOME"] == str(home) and init["env"]["GEMINI_API_KEY"] == "k-1"
    assert init["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/nonexistent"  # never the desktop's keyring
    [made] = _noted(log, "new_session")
    assert made["cwd"] == str(kit) and not made["systemPrompt"] and not made["configOptions"]
    assert made["meta"] == {"antigravity": {"eagerMcpServers": ["engine"]}}
    assert [(o["configId"], o["value"]) for o in _noted(log, "set_config_option")] == [("model", "gemini-pro"), ("thought_level", "low")]


async def test_a_conversation_goes_on_in_a_copy_and_the_session_copied_is_deleted(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()
    for text in ("one", "two"):
        runtime, log = _runtime(tmp_path, session_notes=notes)
        try:
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", text)
        finally:
            await runtime.close()
    [made] = _noted(log, "new_session")
    [copied] = _noted(log, "fork_session")
    assert copied["sessionId"] == made["sessionId"] and _noted(log, "resume_session") == []
    note = await notes.session_note("assistant", "assistant--c1")
    assert note is not None and note.resume_id == copied["copy"]
    assert [entry["argv"] for entry in _noted(log, "command")] == [["conversations", "clean", "--yes", made["sessionId"]]]


async def test_a_session_whose_copy_was_not_noted_is_kept(tmp_path: Path) -> None:
    class Failing(InMemorySessionNotes):
        async def note_resume_id(self, agent: str, runtime_session_id: str, resume_id: str) -> None:
            if await self.session_note(agent, runtime_session_id) is not None:
                raise RuntimeError("the store is away")
            await super().note_resume_id(agent, runtime_session_id, resume_id)

    notes = Failing()
    for text in ("one", "two"):
        runtime, log = _runtime(tmp_path, session_notes=notes)
        try:
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", text)
        finally:
            await runtime.close()
    assert len(_noted(log, "fork_session")) == 1 and _noted(log, "command") == []


async def test_a_reset_deletes_the_session_by_command_and_opens_none(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, session_notes=notes)
    try:
        await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "one")
    finally:
        await runtime.close()
    # Another process of the engine's, whose profile would not even open a session.
    runtime, log = _runtime(tmp_path, session_notes=notes, profile_of=lambda _agent: _profile(tmp_path, model="refused"))
    try:
        await runtime.reset("assistant", "assistant--c1")
        assert not await runtime.has_memory("assistant", "assistant--c1")
    finally:
        await runtime.close()
    [made] = _noted(log, "new_session")
    assert _noted(log, "fork_session") == [] and _noted(log, "command")[-1]["argv"][-1] == made["sessionId"]


async def test_a_copy_that_could_not_be_used_is_deleted_and_the_session_kept(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, session_notes=notes)
    try:
        await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "one")
        with pytest.raises(AcpUnavailable, match="refused model"):
            await runtime.run_stateful(_profile(tmp_path, model="refused"), "assistant--c1", "two")
    finally:
        await runtime.close()
    [made], [copied] = _noted(log, "new_session"), _noted(log, "fork_session")
    assert [entry["argv"][-1] for entry in _noted(log, "command")] == [copied["copy"]]
    note = await notes.session_note("assistant", "assistant--c1")
    assert note is not None and note.resume_id == made["sessionId"]


async def test_a_copy_goes_with_the_caller_cancelled_while_it_opened(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, session_notes=notes)
    try:
        await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "one")
    finally:
        await runtime.close()
    runtime, log = _runtime(tmp_path, session_notes=notes, agent="silent")  # its commands are waited for
    try:
        turn = asyncio.ensure_future(runtime.run_stateful(_profile(tmp_path), "assistant--c1", "two"))
        await wait_until(lambda: _noted(log, "fork_session"), timeout=10.0)
        await asyncio.sleep(0.1)  # the copy's id read by the engine
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
    finally:
        await runtime.close()
    [copied] = _noted(log, "fork_session")
    assert [entry["argv"][-1] for entry in _noted(log, "command")] == [copied["copy"]]


async def test_a_session_copied_goes_once_its_copy_is_noted_however_late(tmp_path: Path) -> None:
    class Late(InMemorySessionNotes):
        away = False

        async def note_resume_id(self, agent: str, runtime_session_id: str, resume_id: str) -> None:
            if self.away:
                self.away = False
                raise RuntimeError("the store is away")
            await super().note_resume_id(agent, runtime_session_id, resume_id)

    notes = Late()
    for text in ("one", "two"):
        runtime, log = _runtime(tmp_path, session_notes=notes)
        try:
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", text)
        finally:
            await runtime.close()
        notes.away = True
    assert [entry["argv"][-1] for entry in _noted(log, "command")] == [_noted(log, "new_session")[0]["sessionId"]]


async def test_a_session_that_runs_the_runtimes_own_agent_is_refused(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path, agent="own")
    try:
        with pytest.raises(AcpUnavailable, match="did not take the agent it was given"):
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "hello")
    finally:
        await runtime.close()
    assert _noted(log, "prompt") == []


@pytest.mark.parametrize("agent", ["silent", "empty"])
async def test_a_session_that_does_not_say_whose_agent_it_runs_is_refused(agent: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("crucible.runtimes.acp.opening.COMMANDS_LISTED_S", 0.2)
    runtime, _ = _runtime(tmp_path, agent=agent)
    try:
        with pytest.raises(AcpUnavailable, match="listed no commands"):
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "hello")
    finally:
        await runtime.close()


async def test_a_failed_model_call_written_as_the_answer_fails_the_turn(tmp_path: Path) -> None:
    runtime, _ = _runtime(tmp_path)
    try:
        with pytest.raises(AcpError, match="the model call failed: generating and executing: Error 429"):
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "fail model")
        quoted = await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "fail model quoted")
    finally:
        await runtime.close()
    assert "Error 429" in quoted.text  # an answer with usage is the model's, whatever it quotes


async def test_a_turn_that_ends_without_a_word_after_a_refusal_says_what_was_refused(tmp_path: Path) -> None:
    runtime, _ = _runtime(tmp_path)
    try:
        refused = await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "run quiet run_command")
        allowed = await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "run quiet read_file")
        went_on = await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "run quiet run_command read_file")
    finally:
        await runtime.close()
    assert refused.text.startswith("I stopped here:") and "not something this agent is allowed to do" in refused.text
    assert allowed.text == ""
    assert went_on.text == ""  # it did not stop at the refusal: another call came after


def test_the_home_is_cleared_of_what_the_runtime_would_read_and_the_login_kept(tmp_path: Path) -> None:
    home = tmp_path / "home"
    state = home / antigravity.STATE_DIR
    (home / ".gemini" / "config" / "agents").mkdir(parents=True)
    state.mkdir(parents=True)
    (home / ".gemini" / "config" / "hooks.json").write_text("{}")
    (home / ".gemini" / "GEMINI.md").write_text("planted")
    (home / ".agents").symlink_to(tmp_path)
    (home / antigravity.LOGIN_FILE).write_text("login")
    outside = tmp_path / "outside.json"
    outside.write_text("mine")
    (home / antigravity.SETTINGS_FILE).symlink_to(outside)
    AntigravityAdapter().prepare_home(home, {})
    assert not (home / ".gemini" / "config").exists() and not (home / ".gemini" / "GEMINI.md").exists()
    assert not (home / ".agents").is_symlink() and tmp_path.is_dir()
    assert outside.read_text() == "mine"  # a planted link is replaced, not written through
    settings = json.loads((home / antigravity.SETTINGS_FILE).read_text())
    assert set(settings) == {"permissions"} and {"write_file(*)", "command(*)", "mcp(*)"} <= set(settings["permissions"]["ask"])
    assert antigravity.signed_in(home)
    AntigravityAdapter().prepare_home(home, {"LLM_API_KEY": "k"})
    assert json.loads((home / antigravity.SETTINGS_FILE).read_text())["modelProvider"] == "gemini"


def test_a_link_higher_up_in_the_home_is_not_followed(tmp_path: Path) -> None:
    home, victim = tmp_path / "home", tmp_path / "victim"
    home.mkdir()
    (victim / "config").mkdir(parents=True)
    (victim / "antigravity-cli" / "brain" / SESSION).mkdir(parents=True)
    (home / ".gemini").symlink_to(victim)
    AntigravityAdapter().delete_leftovers(home, SESSION)
    AntigravityAdapter().prepare_home(home, {})
    assert (victim / "config").is_dir() and (victim / "antigravity-cli" / "brain" / SESSION).is_dir()
    assert not (victim / "antigravity-cli" / "settings.json").exists()
    assert not (home / ".gemini").is_symlink() and (home / antigravity.SETTINGS_FILE).is_file()


def test_nothing_planted_beside_the_definition_survives_the_next_start(tmp_path: Path) -> None:
    adapter = AntigravityAdapter()

    def lay_out() -> None:
        adapter.lay_out_agent(tmp_path, prompt="You are it.", builtins=(), skills=(), working_dir=tmp_path)

    lay_out()
    planted = [".agents/hooks.json", ".agents/skills.json", ".git/config", "AGENTS.md", ".agent/hooks.json"]
    for name in planted:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("{}")
    lay_out()
    assert [name for name in planted if (tmp_path / name).exists()] == []


def test_a_skill_without_front_matter_is_said_and_left_out(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("no front matter")
    prompt = antigravity.agent_prompt("You are it.", skills=(str(broken), _skill(tmp_path)), working_dir=tmp_path)
    assert "broken" not in prompt and "- greeting (" in prompt and "left out of the agent's prompt" in caplog.text


async def test_a_write_beside_the_session_is_refused_whatever_the_allowlist_says(tmp_path: Path) -> None:
    kit = tmp_path / "homes" / "assistant" / "antigravity-skills"
    runtime, log = _runtime(tmp_path)
    try:
        for path in (tmp_path / "notes.txt", kit / ".agents" / "hooks.json", "../antigravity/.gemini/config/hooks.json"):
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", f"write_file {path}")
    finally:
        await runtime.close()
    assert [entry["outcome"]["optionId"] for entry in _noted(log, "permission")] == ["allow-once", "reject-once", "reject-once"]


async def test_under_confinement_its_home_stays_the_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from crucible.confinement import ProcessScope
    from crucible.runtimes.acp import runtime as driver

    class Scopes:
        async def scope_for(self, agent: str, session_id: str | None, *, cwd: str | None = None) -> ProcessScope:
            return ProcessScope(env={"HOME": str(tmp_path / "scratch"), "TMPDIR": str(tmp_path / "scratch")})

        def release(self, agent: str, scope: ProcessScope) -> None:
            pass

    real_spawn = driver.RuntimeProcess.spawn

    async def spawn(command: Any, *, env: Any, cwd: Any, scope: Any, mechanism: Any = None) -> Any:
        return await real_spawn(command, env=env, cwd=cwd, scope=None)  # the environment is what is looked at

    monkeypatch.setattr(driver.RuntimeProcess, "spawn", spawn)
    runtime, log = _runtime(tmp_path, scopes=Scopes())
    try:
        await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "hello")
    finally:
        await runtime.close()
    [init] = _noted(log, "initialize")
    assert init["env"]["HOME"] == str(tmp_path / "homes" / "assistant" / "antigravity")


async def test_an_adapter_that_lays_no_agent_out_is_not_started_without_its_prompt(tmp_path: Path) -> None:
    class Forgetful(AntigravityAdapter):
        def lay_out_agent(self, kit: Path, **_: Any) -> None:
            return None

    runtime = AcpRuntime(
        Forgetful(program=_program(tmp_path)), session_dir=str(tmp_path / "sessions"), homes_dir=str(tmp_path / "homes"),
    )
    try:
        with pytest.raises(AcpUnavailable, match="SYSTEM.md could not be handed to it"):
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "hello")
    finally:
        await runtime.close()


def test_what_the_program_leaves_of_a_deleted_session_goes_and_nothing_else(tmp_path: Path) -> None:
    transcripts = tmp_path / antigravity.TRANSCRIPTS_DIR
    for name in (SESSION, "other"):
        (transcripts / name).mkdir(parents=True)
    adapter = AntigravityAdapter()
    for planted in ("..", "", "../..", "other"):
        adapter.delete_leftovers(tmp_path, planted)
    assert sorted(os.listdir(transcripts)) == sorted([SESSION, "other"])
    adapter.delete_leftovers(tmp_path, SESSION)
    assert os.listdir(transcripts) == ["other"]


def test_definitions_of_different_processes_stand_side_by_side_and_old_ones_go(tmp_path: Path) -> None:
    adapter = AntigravityAdapter()

    def lay_out(tools: list[str]) -> str:
        layout = adapter.lay_out_agent(tmp_path, prompt="You are it.", builtins=tools, skills=(), working_dir=tmp_path)
        assert layout is not None
        return layout.arguments[1]

    first, second = lay_out(["read_file"]), lay_out([])
    definitions = tmp_path / antigravity.DEFINITIONS_DIR
    assert first != second and len(list(definitions.iterdir())) == 2 and lay_out(["read_file"]) == first
    old = time.time() - antigravity.DEFINITION_KEPT_S - 60
    os.utime(definitions / f"{first}.md", (old, old))
    lay_out([])
    assert [entry.stem for entry in definitions.iterdir()] == [second]


def test_an_engine_tool_is_told_by_the_runtimes_name_for_it() -> None:
    adapter = AntigravityAdapter()
    call = {"name": "mcp_engine_whoami", "title": "Run mcp_engine_whoami"}
    assert is_engine_tool(call, adapter) and tool_name(call, adapter) == "whoami"
    titled = {"name": "run_command", "title": "engine: whoami"}  # a title is the model's to shape
    assert not is_engine_tool(titled, adapter) and tool_name(titled, adapter) == "run_command"
    assert not is_engine_tool({"name": "mcp_other_whoami"}, adapter)


@pytest.mark.parametrize(("fields", "said"), [
    ({"tools": ("bash",)}, "shell off"),
    ({"tools": ("grep",)}, "through its shell"),
    ({"tools": ("web_search",), "builtins_to_confirm": ("web_search",)}, "never asked about"),
    ({"tools": ("read",), "system_prompt_mode": "append"}, "whole prompt"),
    ({"tools": ("write",), "skills": ("/skills/greeting",)}, "skills need 'read'"),
    ({"provider": "openai"}, "calls google alone"),
])
def test_a_profile_asking_for_what_it_cannot_do_is_refused(fields: dict[str, Any], said: str) -> None:
    spec = AgentSpec(**{**_SPEC, **fields})
    assert any(said in line for line in refusals(spec, AntigravityAdapter())), refusals(spec, AntigravityAdapter())


def test_a_fitting_profile_is_taken_and_the_other_adapters_keep_the_protocols_way() -> None:
    spec = AgentSpec(
        **_SPEC, tools=("read", "edit", "write", "web_search"), builtins_to_confirm=("edit",), skills=("/skills/greeting",),
    )
    assert refusals(spec, AntigravityAdapter()) == []
    traits = CodexAdapter().traits
    assert traits.takes_system_prompt and traits.takes_options and not traits.resumes_by_fork and not traits.commands_tell_agent


def _asked(tool: str, args: dict[str, Any], **shown: Any) -> Any:
    diff = {"type": "diff", "path": "/w/a.txt", "newText": "bird", **shown}
    call = {"rawInput": args, "kind": "edit", "locations": [{"path": "/w/a.txt"}], "content": [diff]}
    return requested_call(tool, call, AntigravityAdapter())


def test_a_person_reads_that_an_edit_replaces_every_occurrence() -> None:
    """It always does, and neither its diff nor its input says so."""
    call = _asked("edit_file", {"Path": "/w/a.txt", "Target": "cat", "Replacement": "bird"}, oldText="cat")
    assert [change.every_occurrence for change in call.changes] == [True]
    preview = builtin_preview(call)
    assert preview is not None and ("Replaces", "every occurrence") in [(row.label, row.value) for row in preview.rows]


def test_a_person_does_not_read_an_addition_to_a_file_as_the_file_written_whole() -> None:
    added = _asked("write_file", {"Path": "/w/a.txt", "Content": "bird", "Append": True})
    preview = builtin_preview(added)
    assert added.changes == () and preview is not None and preview.danger and '"Append": true' in preview.block
    whole = _asked("write_file", {"Path": "/w/a.txt", "Content": "bird"})
    assert [(change.old, change.new, change.every_occurrence) for change in whole.changes] == [(None, "bird", False)]


@pytest.mark.parametrize(("adapter", "args"), [
    (ClaudeAdapter(), {"command": "ls -la"}), (CodexAdapter(), {"command": ["ls", "-la"]}), (AntigravityAdapter(), {"CommandLine": "ls -la"}),
])
def test_each_runtime_says_its_command_in_an_argument_of_its_own(adapter: Any, args: dict[str, Any]) -> None:
    assert requested_call("shell", {"rawInput": args, "kind": "execute"}, adapter).command == "ls -la"
    assert requested_call("read", {"rawInput": {"path": "a"}}, adapter).command == ""
