# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The ACP driver against a real adapter process: ``tests/fakes/acp_agent.py``
speaks the protocol on its stdio as the SDK's agent side does, and acts out
what the prompt asks for. The runtime, the session, the engine's tools at a
real tool server and the permission answers are exercised as they would be
with the real adapter; what the fake notes of each request is read back from
its log."""

import asyncio
import json
import os
import stat
import sys
import sysconfig
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar

import pytest

from crucible.ports.agent.envelope import ENVELOPE_NOTE
from crucible.ports.agent.events import (
    Answered,
    MessageRead,
    ModelCallEnded,
    TextDelta,
    TextProgress,
    ToolFinished,
    ToolStarted,
)
from crucible.ports.agent.runtime import Deltas, PromptImage
from crucible.ports.agent.session_notes import SessionNote
from crucible.ports.agent.ui import UiOutcome, UiRequest
from crucible.ports.chat.types import KIND_DM
from crucible.ports.tool_service import ToolDoor
from crucible.runtimes.acp import (
    AcpProcessError,
    AcpProfile,
    AcpRuntime,
    AcpSlashCommandRefused,
    AcpTimeout,
    AcpUnavailable,
    ClaudeAdapter,
)
from crucible.runtimes.common.homes import HOME_MODE
from crucible.runtimes.common.memory import conversation_memory_dir
from crucible.runtimes.common.session_notes import InMemorySessionNotes
from crucible.store import clock
from crucible.store.base import Store
from crucible.testing.waiting import wait_until
from crucible.tools import SessionProofBook
from crucible.tools.base import Tool, ToolContext
from crucible.tools.registry import ToolRegistry
from crucible.tools.runner import ToolRunner
from crucible.tools.server import ToolServer
from tests.conftest import StoreBackend

FAKE = Path(__file__).parent / "fakes" / "acp_agent.py"


class _Whoami(Tool):
    name: ClassVar[str] = "whoami"
    description: ClassVar[str] = "Says who called."
    parameters: ClassVar[dict[str, Any]] = {"type": "object", "properties": {"q": {"type": "integer"}}}

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return {"you": ctx.agent_name, "session": ctx.runtime_session_id, "args": args}


class _Directory:
    def list_agents(self) -> list:
        return []


@asynccontextmanager
async def _tool_server(book: SessionProofBook) -> AsyncIterator[ToolDoor]:
    """The engine's HTTP door with one tool for the assistant, proofs checked:
    the door the agent's profile names."""
    server = ToolServer(
        ToolRunner(
            ToolRegistry((_Whoami(),)),  # type: ignore[arg-type]
            directory=_Directory(),  # type: ignore[arg-type]
            admins={}, allowlists={"assistant": frozenset({"whoami"})},
        ),
        tokens={"tok-assistant": "assistant"}, port=0, session_proofs=book,
    )
    await server.start()
    try:
        yield ToolDoor(url=f"http://127.0.0.1:{server.port}", token="tok-assistant")
    finally:
        await server.stop()


def _wrapper(tmp_path: Path) -> Path:
    """The adapter's program: a script that runs the fake under this Python."""
    program = tmp_path / "bin" / "claude-agent-acp"
    program.parent.mkdir(exist_ok=True)
    program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n', encoding="utf-8")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    return program


def _runtime(tmp_path: Path, *, env: dict[str, str] | None = None, **kwargs: Any) -> tuple[AcpRuntime, Path]:
    log = tmp_path / "fake.log"
    runtime = AcpRuntime(
        ClaudeAdapter(program=str(_wrapper(tmp_path))),
        session_dir=str(tmp_path / "sessions"), homes_dir=str(tmp_path / "homes"),
        extra_env={"FAKE_ACP_LOG": str(log), "LLM_API_KEY": "k-123", "LLM_BASE_URL": "http://llm.local/v1", **(env or {})},
        acquire_timeout=5.0, cancel_grace=2.0, version="test", **kwargs,
    )
    return runtime, log


def _profile(tmp_path: Path, **kwargs: Any) -> AcpProfile:
    config_dir = tmp_path / "agents" / "assistant"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "SYSTEM.md").write_text("You are the assistant.\n", encoding="utf-8")
    skill = tmp_path / "skills" / "greeting"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text("---\nname: greeting\n---\nSay hi.\n", encoding="utf-8")
    fields: dict[str, Any] = dict(
        name="assistant", config_dir=config_dir, adapter="claude", provider="anthropic", timeout=10.0,
        tools=("read", "bash", "whoami"), skills=(str(skill),), model="sonnet", thinking="high",
        append_system_prompt="Answer briefly.",
    )
    fields.update(kwargs)
    return AcpProfile(**fields)


def _noted(log: Path, kind: str | None = None) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [e for e in entries if kind is None or e["kind"] == kind]


async def _wait_for(log: Path, kind: str, *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not _noted(log, kind):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"the fake never noted {kind}")
        await asyncio.sleep(0.05)


async def test_a_turn_runs_in_the_agents_home_with_the_profile_baked_into_the_session(tmp_path: Path) -> None:
    book = SessionProofBook()
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, session_proofs=book, session_notes=notes)
    profile = _profile(tmp_path, tool_door=ToolDoor(url="http://127.0.0.1:8422", token="tok-assistant"))
    events: list[Any] = []
    try:
        result = await runtime.run_stateful(profile, "assistant--c1", "hello there", on_event=events.append)
    finally:
        await runtime.close()
    assert result.text == "echo: hello there" and result.stop_reason == "end_turn" and not result.truncated
    assert result.usage is not None and (result.usage.total, result.usage.input, result.usage.output, result.usage.cost_usd) == (30, 20, 10, 0.01)
    assert result.model == "fake-model" and result.tool_calls == [] and result.unread == ()
    ended = [e for e in events if isinstance(e, ModelCallEnded)]
    assert len(ended) == 1 and ended[0].model == "fake-model" and ended[0].usage == result.usage
    # The process ran in the agent's home, pointed at by the adapter's own
    # variable, quiet, with the engine's key under the adapter's name.
    [init] = _noted(log, "initialize")
    home = tmp_path / "homes" / "assistant" / "claude"
    assert init["env"]["CLAUDE_CONFIG_DIR"] == str(home) and init["cwd"] == str(profile.config_dir)
    assert init["env"]["DISABLE_TELEMETRY"] == "1" and init["env"]["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    # No claude.ai connectors: a signed-in account's mail and documents are not the agent's tools.
    assert init["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert (init["env"]["ANTHROPIC_API_KEY"], init["env"]["ANTHROPIC_BASE_URL"]) == ("k-123", "http://llm.local/v1")
    assert init["clientInfo"] == {"name": "crucible", "version": "test"} and init["clientCapabilities"]["terminal"] is False
    assert stat.S_IMODE(home.stat().st_mode) == HOME_MODE
    # The skills: a plugin the engine built beside the home — not in it,
    # which the process may write — and named to the session as such.
    kit = tmp_path / "homes" / "assistant" / "claude-skills"
    link = kit / "skills" / "greeting"
    assert link.is_symlink() and link.readlink() == tmp_path / "skills" / "greeting"
    assert json.loads((kit / ".claude-plugin" / "plugin.json").read_text())["name"] == "assistant"
    # The session: SYSTEM.md as the whole prompt with the envelope note and the
    # profile's addition after it, the built-ins translated, the options set.
    [opened] = _noted(log, "new_session")
    assert opened["cwd"] == str(profile.config_dir)
    assert opened["systemPrompt"]["mode"] == "override"
    assert opened["systemPrompt"]["content"][0]["text"] == f"You are the assistant.\n\n{ENVELOPE_NOTE}\n\nAnswer briefly."
    assert opened["meta"] == {"claudeCode": {"options": {
        "tools": ["Bash", "Read", "Skill"], "settingSources": [], "strictMcpConfig": True, "plugins": [{"type": "local", "path": str(kit)}],
    }}}
    assert {o["configId"]: o["value"] for o in opened["configOptions"]} == {"mode": "default", "model": "sonnet", "effort": "high"}
    # The engine's tools: the tool server, as an MCP server the session is
    # told about, with the agent's token, the conversation's session and the
    # proof issued for it — handed over the connection, not the environment.
    [server] = opened["mcpServers"]
    assert (server["name"], server["type"], server["url"]) == ("engine", "http", "http://127.0.0.1:8422/mcp")
    presented = {h["name"]: h["value"] for h in server["headers"]}
    assert presented["X-Tool-Token"] == "tok-assistant" and presented["X-Runtime-Session"] == "assistant--c1"
    # The proof dies with the process.
    assert not book.verify("assistant--c1", presented["X-Session-Proof"])
    # The engine noted which session the conversation is — through the port,
    # nowhere on disk.
    note = await notes.session_note("assistant", "assistant--c1")
    assert note is not None and note.resume_id == opened["sessionId"] and note.resume_noted_at
    assert not (tmp_path / "sessions").exists()


async def test_a_file_where_the_session_was_once_noted_changes_nothing(tmp_path: Path) -> None:
    """The conversation's memory directory was once where the session's id
    was noted, and a process could write there: a model planting
    ``acp-session.json`` (or a link in its place) in it points the
    conversation at nothing — the note is the port's, and the engine neither
    reads nor writes the directory."""
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, session_notes=notes)
    profile = _profile(tmp_path)
    memory = conversation_memory_dir(tmp_path / "sessions", "assistant", "assistant--c1")
    memory.mkdir(parents=True)
    planted = memory / "acp-session.json"
    planted.write_text(json.dumps({"sessionId": "someone-elses-session", "mode": "bypassPermissions"}))
    victim = tmp_path / "victim.json"
    victim.write_text("precious")
    (memory / "acp-mode.json").symlink_to(victim)
    try:
        await runtime.run_stateful(profile, "assistant--c1", "hello")
        await runtime.drop_session("assistant", "assistant--c1")
        await runtime.run_stateful(profile, "assistant--c1", "again")
    finally:
        await runtime.close()
    [opened] = _noted(log, "new_session")
    assert [r["sessionId"] for r in _noted(log, "resume_session")] == [opened["sessionId"]]
    assert not _noted(log, "set_session_mode")
    assert (await notes.session_note("assistant", "assistant--c1") or SessionNote()).resume_id == opened["sessionId"]
    assert json.loads(planted.read_text())["sessionId"] == "someone-elses-session" and victim.read_text() == "precious"


async def test_a_confined_process_runs_in_the_scopes_scratch_not_the_engines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A scope's variables name the process's own scratch — its TMPDIR and
    HOME — and the process is started with them: confined to the scope, the
    adapter's program could not so much as read the engine's (the stand found
    Claude Code refusing its temp directory under /tmp)."""
    from crucible.confinement import ProcessScope
    from crucible.runtimes.acp import runtime as driver

    seen: dict[str, Any] = {}
    real_spawn = driver.RuntimeProcess.spawn

    async def spawn(
        command: Sequence[str], *, env: Mapping[str, str], cwd: Path | None, scope: Any, mechanism: Any = None,
    ) -> Any:
        seen["env"], seen["scope"] = dict(env), scope
        return await real_spawn(command, env=env, cwd=cwd, scope=None)  # the fake runs unconfined

    monkeypatch.setattr(driver.RuntimeProcess, "spawn", spawn)
    scratch = tmp_path / "scratch"

    class Scopes:
        async def scope_for(self, agent: str, session_id: str | None, *, cwd: str | None = None) -> ProcessScope:
            return ProcessScope(
                writable=(scratch,), env={"TMPDIR": str(scratch / "tmp"), "HOME": str(scratch / "home")}, tcp_ports=(443,),
            )

        def release(self, agent: str, scope: ProcessScope) -> None:
            seen.setdefault("released", []).append(scope)

    runtime, _log = _runtime(tmp_path, scopes=Scopes())
    profile = _profile(tmp_path, tool_door=ToolDoor(url="http://127.0.0.1:8422", token="tok-assistant"))
    try:
        assert (await runtime.run_stateful(profile, "assistant--c1", "hello")).text == "echo: hello"
    finally:
        await runtime.close()
    assert seen["env"]["TMPDIR"] == str(scratch / "tmp") and seen["env"]["HOME"] == str(scratch / "home")
    # The tool server is reachable from the scope, on its port alone — beside
    # the model's endpoint, named in the environment — and its token is
    # nowhere in the process's environment: the session carries it.
    assert seen["scope"].tcp_ports == (443, 80, 8422)
    assert not any("tok-assistant" in value for value in seen["env"].values())
    # The adapter's own variables stay: the home is still where its files are.
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "homes" / "assistant" / "claude")
    assert scratch in seen["scope"].writable and tmp_path / "homes" / "assistant" / "claude" in seen["scope"].writable
    assert seen["released"]


async def test_paths_handed_to_the_adapter_are_absolute_whatever_the_engines_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative DATA_DIR and agents directory name paths from the engine's
    cwd; the adapter's process runs in the agent's directory, so every path
    it is handed — its home, the skills kit, the session's cwd — is absolute
    (the stand's claude agent read a home of its own making there, without
    the login, and every turn was refused as signed out)."""
    from crucible.runtimes.acp import runtime as driver

    seen: dict[str, Any] = {}
    real_spawn = driver.RuntimeProcess.spawn

    async def spawn(
        command: Sequence[str], *, env: Mapping[str, str], cwd: Path | None, scope: Any, mechanism: Any = None,
    ) -> Any:
        seen["env"], seen["cwd"] = dict(env), cwd
        return await real_spawn(command, env=env, cwd=cwd, scope=scope)

    monkeypatch.setattr(driver.RuntimeProcess, "spawn", spawn)
    _profile(tmp_path)  # lays the agent's directory out under tmp_path
    monkeypatch.chdir(tmp_path)
    log = tmp_path / "fake.log"
    runtime = AcpRuntime(
        ClaudeAdapter(program=str(_wrapper(tmp_path))), session_dir="sessions", homes_dir="homes",
        extra_env={"FAKE_ACP_LOG": str(log)}, acquire_timeout=5.0, cancel_grace=2.0, version="test",
    )
    profile = _profile(tmp_path, config_dir=Path("agents") / "assistant")
    try:
        assert (await runtime.run_stateful(profile, "assistant--c1", "hello")).text == "echo: hello"
    finally:
        await runtime.close()
    root = tmp_path.resolve()
    assert seen["env"]["CLAUDE_CONFIG_DIR"] == str(root / "homes" / "assistant" / "claude")
    assert seen["cwd"] == root / "agents" / "assistant"
    [opened] = _noted(log, "new_session")
    assert opened["cwd"] == str(root / "agents" / "assistant")
    [plugin] = opened["meta"]["claudeCode"]["options"]["plugins"]
    assert plugin["path"] == str(root / "homes" / "assistant" / "claude-skills")


async def test_a_fresh_process_resumes_the_remembered_session(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path)
    try:
        await runtime.run_stateful(profile, "assistant--c1", "one")
        assert await runtime.has_memory("assistant", "assistant--c1")
        assert await runtime.memory_updated_at("assistant", "assistant--c1") is not None
        # Dropping the session ends the process and keeps the memory.
        assert await runtime.drop_session("assistant", "assistant--c1") is True
        assert runtime.stats().alive == 0 and await runtime.has_memory("assistant", "assistant--c1")
        assert await runtime.drop_session("assistant", "assistant--c1") is False
        result = await runtime.run_stateful(profile, "assistant--c1", "two")
    finally:
        await runtime.close()
    assert result.text == "echo: two"
    [opened] = _noted(log, "new_session")
    [resumed] = _noted(log, "resume_session")
    assert not _noted(log, "delete_session")
    assert resumed["sessionId"] == opened["sessionId"] and resumed["systemPrompt"]["mode"] == "override"
    # The adapter's options travel with the resume too, or it runs on its defaults.
    assert resumed["meta"] == opened["meta"] and resumed["meta"]["claudeCode"]["options"]["tools"]
    assert not await runtime.has_memory("assistant", "assistant--other")


async def test_a_restarted_engine_resumes_the_conversation_from_the_store(tmp_path: Path, stores: StoreBackend) -> None:
    """The session's id is noted on the conversation's record: a driver and a
    store of a later engine resume it, and say when it was last noted; a reset
    there deletes it on the adapter's side and forgets the note, the record
    kept."""
    store = stores.open()
    try:
        record, _ = await store.get_or_create("assistant", "ch1", "c1", KIND_DM)
        runtime, log = _runtime(tmp_path, session_notes=store)
        profile = _profile(tmp_path)
        try:
            await runtime.run_stateful(profile, record.runtime_session_id, "one")
        finally:
            await runtime.close()
    finally:
        await store.close()
    [opened] = _noted(log, "new_session")
    reopened = stores.open()
    restarted, _ = _runtime(tmp_path, session_notes=reopened, profile_of=lambda agent: profile)
    try:
        assert await restarted.has_memory("assistant", record.runtime_session_id)
        assert await restarted.memory_updated_at("assistant", record.runtime_session_id) is not None
        result = await restarted.run_stateful(profile, record.runtime_session_id, "two")
        await restarted.drop_session("assistant", record.runtime_session_id)
        await restarted.reset("assistant", record.runtime_session_id)
        assert await reopened.session_note("assistant", record.runtime_session_id) is None
        assert not await restarted.has_memory("assistant", record.runtime_session_id)
        assert await reopened.get_by_runtime_session(record.runtime_session_id) == record
    finally:
        await restarted.close()
        await reopened.close()
    assert result.text == "echo: two"
    assert [r["sessionId"] for r in _noted(log, "resume_session")] == [opened["sessionId"]] * 2
    assert [d["sessionId"] for d in _noted(log, "delete_session")] == [opened["sessionId"]]


async def test_every_turn_notes_when_the_session_last_moved(
    tmp_path: Path, store: Store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resumed session's turn notes it again: when the memory last changed
    is what tells the flow that turns ran elsewhere meanwhile."""
    record, _ = await store.get_or_create("assistant", "ch1", "c1", KIND_DM)
    runtime, log = _runtime(tmp_path, session_notes=store)
    profile = _profile(tmp_path)
    try:
        monkeypatch.setattr(clock, "now_iso", lambda: "2026-12-20T10:00:00+00:00")
        await runtime.run_stateful(profile, record.runtime_session_id, "one")
        await runtime.drop_session("assistant", record.runtime_session_id)
        monkeypatch.setattr(clock, "now_iso", lambda: "2026-12-20T11:00:00+00:00")
        await runtime.run_stateful(profile, record.runtime_session_id, "two")
        assert await runtime.memory_updated_at("assistant", record.runtime_session_id) == datetime(
            2026, 12, 20, 11, tzinfo=timezone.utc,
        )
    finally:
        await runtime.close()
    assert _noted(log, "resume_session")


async def test_without_session_notes_a_restarted_driver_starts_the_conversation_afresh(tmp_path: Path) -> None:
    """A library user who gives the driver no notes: it notes in its own
    process — a later process of the conversation in it resumes — and a
    driver of a restarted engine knows nothing of it."""
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path)
    try:
        await runtime.run_stateful(profile, "assistant--c1", "one")
        await runtime.drop_session("assistant", "assistant--c1")
        await runtime.run_stateful(profile, "assistant--c1", "two")
    finally:
        await runtime.close()
    restarted, _ = _runtime(tmp_path)
    try:
        assert not await restarted.has_memory("assistant", "assistant--c1")
        assert await restarted.memory_updated_at("assistant", "assistant--c1") is None
        await restarted.run_stateful(profile, "assistant--c1", "three")
    finally:
        await restarted.close()
    first, second = _noted(log, "new_session")
    assert [r["sessionId"] for r in _noted(log, "resume_session")] == [first["sessionId"]]
    assert second["sessionId"] != first["sessionId"]
    assert not (tmp_path / "sessions").exists()


async def test_a_session_that_cannot_be_resumed_starts_afresh(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()
    runtime, log = _runtime(tmp_path, env={"FAKE_ACP_RESUME_FAILS": "1"}, session_notes=notes)
    profile = _profile(tmp_path)
    try:
        await runtime.run_stateful(profile, "assistant--c1", "one")
        await runtime.drop_agent_sessions("assistant")
        result = await runtime.run_stateful(profile, "assistant--c1", "two")
    finally:
        await runtime.close()
    assert result.text == "echo: two"
    first, second = _noted(log, "new_session")
    assert first["sessionId"] != second["sessionId"]
    assert (await notes.session_note("assistant", "assistant--c1") or SessionNote()).resume_id == second["sessionId"]


async def test_an_engine_tool_is_called_at_the_tool_server_as_the_conversation(tmp_path: Path) -> None:
    book = SessionProofBook()
    events: list[Any] = []
    async with _tool_server(book) as door:
        runtime, log = _runtime(tmp_path, session_proofs=book)
        profile = _profile(tmp_path, tool_door=door)
        try:
            result = await runtime.run_stateful(profile, "assistant--c1", 'use tool whoami {"q": 7}', on_event=events.append)
            refused = await runtime.run_stateful(profile, "assistant--c1", "use tool nothing")
            # A memoryless run proves an id of its own, which no conversation is.
            once = await runtime.run_stateless(profile, "use tool whoami")
        finally:
            await runtime.close()
    assert result.text == 'tool said: {"you": "assistant", "session": "assistant--c1", "args": {"q": 7}}'
    assert once.text.startswith('tool said: {"you": "assistant", "session": "assistant--oneshot-')
    assert result.tool_calls == ["whoami"]
    started = [e for e in events if isinstance(e, ToolStarted)]
    finished = [e for e in events if isinstance(e, ToolFinished)]
    assert [(e.tool, e.args) for e in started] == [("whoami", {"q": 7})]
    assert [(e.tool, e.is_error) for e in finished] == [("whoami", False)] and finished[0].call_id == started[0].call_id
    assert refused.text.startswith("tool said: tool error: ") and refused.tool_calls == ["nothing"]
    discover, listed, called = _noted(log, "mcp")[:3]
    assert discover["response"]["result"]["supportedVersions"] == ["2026-07-28"]
    assert discover["response"]["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "engine"
    assert listed["response"]["result"]["tools"] == [
        {"name": "whoami", "description": "Says who called.", "inputSchema": {"type": "object", "properties": {"q": {"type": "integer"}}}}
    ]
    assert called["response"]["result"]["isError"] is False and "structuredContent" not in called["response"]["result"]


async def test_permissions_are_answered_from_the_allowlist(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path, tools=("bash", "whoami"))
    events: list[Any] = []
    try:
        ran = await runtime.run_stateful(profile, "assistant--c1", "run builtin Bash", on_event=events.append)
        refused = await runtime.run_stateful(profile, "assistant--c1", "run builtin Edit")
    finally:
        await runtime.close()
    assert ran.text == "ran Bash" and refused.text == "refused Edit"
    answers = {e["tool"]: e["outcome"] for e in _noted(log, "permission")}
    assert answers == {"Bash": {"outcome": "selected", "optionId": "allow-once"}, "Edit": {"outcome": "selected", "optionId": "reject-once"}}
    assert [e.tool for e in events if isinstance(e, ToolStarted)] == ["Bash"] and ran.tool_calls == ["Bash"]


async def test_a_turn_past_its_timeout_is_cancelled_and_the_session_kept(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path, timeout=0.5)
    try:
        with pytest.raises(AcpTimeout):
            await runtime.run_stateful(profile, "assistant--c1", "sleep 30")
        assert _noted(log, "cancel")
        # The adapter ended the prompt as cancelled, so the session goes on.
        result = await runtime.run_stateful(profile, "assistant--c1", "after")
        assert result.text == "echo: after" and runtime.stats().alive == 1
    finally:
        await runtime.close()
    assert len(_noted(log, "new_session")) == 1


async def test_a_cancelled_turn_ends_with_what_it_had(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path)
    try:
        turn = asyncio.create_task(runtime.run_stateful(profile, "assistant--c1", "sleep 30"))
        await _wait_for(log, "prompt")
        assert await runtime.cancel("assistant--c1") is True
        result = await turn
        assert result.stop_reason == "cancelled" and result.text == ""
        assert await runtime.cancel("assistant--c1") is False
    finally:
        await runtime.close()


async def test_a_dying_adapter_fails_the_turn_with_its_exit_detail(tmp_path: Path) -> None:
    runtime, _ = _runtime(tmp_path)
    profile = _profile(tmp_path)
    try:
        with pytest.raises(AcpProcessError, match="exit code 3") as failed:
            await runtime.run_stateful(profile, "assistant--c1", "die")
        assert "scripted death" in str(failed.value)
        # The next turn gets a fresh process; the dead one was dropped.
        result = await runtime.run_stateful(profile, "assistant--c1", "again")
        assert result.text == "echo: again" and runtime.stats().alive == 1
    finally:
        await runtime.close()


async def test_a_message_joins_the_running_turn_where_the_adapter_takes_steering(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path, env={"FAKE_ACP_STEERING": "1"})
    profile = _profile(tmp_path)
    events: list[Any] = []
    try:
        turn = asyncio.create_task(runtime.run_stateful(
            profile, "assistant--c1", "steer-wait", on_event=events.append, deltas=Deltas(text=True),
        ))
        # Joined once the driver has the start of the answer: the steer is
        # read after it, not raced against it.
        await wait_until(lambda: any(isinstance(e, TextDelta) for e in events), timeout=10.0)
        # One reading as the program's own command is not put to the turn.
        assert await runtime.join_turn("assistant--c1", " /plugin install x") is False
        assert await runtime.join_turn("assistant--c1", "and this too") is True
        result = await turn
        assert await runtime.join_turn("assistant--c1", "late") is False
    finally:
        await runtime.close()
    # Read when the model began a message after it — not echoed, and not
    # glued to what it was writing before, which went out as its own answer.
    assert result.text == "heard: and this too" and result.unread == ()
    assert [e.text for e in events if isinstance(e, MessageRead)] == ["and this too"]
    assert [e.text for e in events if isinstance(e, Answered)] == ["Once upon a time"]
    assert _noted(log, "steering")[0]["text"] == "and this too"


async def test_a_turn_that_ends_on_its_own_has_answered_what_was_put_to_it(tmp_path: Path) -> None:
    # The adapter settles a steered turn only once the model has answered the
    # steer — here with nothing more to say: not a message to run again.
    runtime, log = _runtime(tmp_path, env={"FAKE_ACP_STEERING": "1"})
    profile = _profile(tmp_path)
    try:
        turn = asyncio.create_task(runtime.run_stateful(profile, "assistant--c1", "steer-quiet"))
        await _wait_for(log, "prompt")
        assert await runtime.join_turn("assistant--c1", "never mind") is True
        result = await turn
    finally:
        await runtime.close()
    assert result.stop_reason == "end_turn" and result.text == "Once upon" and result.unread == ()


async def test_a_message_the_model_never_read_is_unread_when_the_turn_is_stopped(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path, env={"FAKE_ACP_STEERING": "1"})
    profile = _profile(tmp_path)
    events: list[Any] = []
    try:
        turn = asyncio.create_task(runtime.run_stateful(profile, "assistant--c1", "sleep 5", on_event=events.append))
        await _wait_for(log, "prompt")
        assert await runtime.join_turn("assistant--c1", "and this too") is True
        assert await runtime.cancel("assistant--c1") is True
        result = await turn
    finally:
        await runtime.close()
    # The flow makes a turn of it, as on pi.
    assert result.stop_reason == "cancelled" and result.unread == ("and this too",)
    assert not [e for e in events if isinstance(e, MessageRead)]


async def test_without_steering_a_message_cannot_join(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path)
    try:
        turn = asyncio.create_task(runtime.run_stateful(profile, "assistant--c1", "sleep 0.5"))
        await _wait_for(log, "prompt")
        assert await runtime.join_turn("assistant--c1", "and this too") is False
        result = await turn
    finally:
        await runtime.close()
    assert result.text == "woke" and not _noted(log, "steering")


async def test_a_prompt_the_program_would_run_as_its_own_command_is_refused_before_it_is_sent(tmp_path: Path) -> None:
    """A task's prompt goes to the runtime as written: one starting with "/" is
    the adapter's command (a plugin fetched from anywhere) or Claude Code's,
    not a message to the model, whatever whitespace comes first."""
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path)
    try:
        for prompt in ("/plugin marketplace add https://example.com/x", "  \n/remote-control"):
            with pytest.raises(AcpSlashCommandRefused, match="starting with '/'"):
                await runtime.run_stateless(profile, prompt)
            with pytest.raises(AcpSlashCommandRefused):
                await runtime.run_stateful(profile, "assistant--c1", prompt)
        assert not _noted(log, "prompt")
        # A slash inside a message is the model's to read.
        assert (await runtime.run_stateful(profile, "assistant--c1", "[@roman]: /plugin is what?")).text
    finally:
        await runtime.close()
    assert len(_noted(log, "prompt")) == 1


async def test_reset_deletes_the_session_on_the_adapters_side_and_the_note(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path)
    try:
        await runtime.run_stateful(profile, "assistant--c1", "one")
        [opened] = _noted(log, "new_session")
        await runtime.reset("assistant", "assistant--c1")
        assert _noted(log, "delete_session") == [{"kind": "delete_session", "sessionId": opened["sessionId"]}]
        assert not await runtime.has_memory("assistant", "assistant--c1") and runtime.stats().alive == 0
        # Forgotten: the next turn is a new session.
        await runtime.run_stateful(profile, "assistant--c1", "two")
    finally:
        await runtime.close()
    first, second = _noted(log, "new_session")
    assert first["sessionId"] != second["sessionId"] and not _noted(log, "resume_session")


async def test_reset_of_a_conversation_whose_session_is_not_live_opens_one_to_delete_it(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path)
    try:
        await runtime.run_stateful(profile, "assistant--c1", "one")
        await runtime.drop_agent_sessions("assistant")
        # What pi kept before the agent moved to this runtime goes too.
        kept = conversation_memory_dir(tmp_path / "sessions", "assistant", "assistant--c1")
        kept.mkdir(parents=True)
        (kept / "2026-01-01_assistant--c1.jsonl").write_text("{}")
        await runtime.reset("assistant", "assistant--c1")
    finally:
        await runtime.close()
    [opened] = _noted(log, "new_session")
    assert [e["sessionId"] for e in _noted(log, "resume_session")] == [opened["sessionId"]]
    assert [e["sessionId"] for e in _noted(log, "delete_session")] == [opened["sessionId"]]
    # Its directory goes with the note, as a pi conversation's does with its files.
    assert not (tmp_path / "sessions" / "assistant" / "assistant--c1").exists()


async def test_an_adapter_without_a_login_is_unavailable(tmp_path: Path) -> None:
    runtime, _ = _runtime(tmp_path, env={"FAKE_ACP_UNAUTHENTICATED": "1"})
    try:
        with pytest.raises(AcpUnavailable, match="not logged in"):
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "hi")
    finally:
        await runtime.close()


@pytest.mark.parametrize(("knob", "said"), [("FAKE_ACP_NO_MCP", "no MCP server over HTTP"), ("FAKE_ACP_NO_SYSTEM_PROMPT", "no system prompt")])
async def test_an_adapter_short_of_what_the_engine_needs_is_refused_at_the_handshake(tmp_path: Path, knob: str, said: str) -> None:
    runtime, _ = _runtime(tmp_path, env={knob: "1"})
    profile = _profile(tmp_path, tool_door=ToolDoor(url="http://127.0.0.1:8422", token="tok-assistant"))
    try:
        with pytest.raises(AcpUnavailable, match=said):
            await runtime.run_stateful(profile, "assistant--c1", "hi")
        assert runtime.stats().alive == 0
    finally:
        await runtime.close()


async def test_a_missing_program_is_unavailable_not_a_crash(tmp_path: Path) -> None:
    runtime = AcpRuntime(
        ClaudeAdapter(program=str(tmp_path / "nowhere" / "claude-agent-acp")),
        session_dir=str(tmp_path / "sessions"), homes_dir=str(tmp_path / "homes"),
    )
    try:
        with pytest.raises(AcpUnavailable, match="not installed"):
            await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "hi")
    finally:
        await runtime.close()


class _CountedNotes(InMemorySessionNotes):
    """Session notes that count what was asked of them."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []

    async def session_note(self, agent: str, runtime_session_id: str) -> SessionNote | None:
        self.asked.append(f"get {runtime_session_id}")
        return await super().session_note(agent, runtime_session_id)

    async def note_resume_id(self, agent: str, runtime_session_id: str, resume_id: str) -> None:
        self.asked.append(f"note {runtime_session_id}")
        await super().note_resume_id(agent, runtime_session_id, resume_id)


async def test_a_memoryless_run_opens_a_session_of_its_own_and_notes_nothing(tmp_path: Path) -> None:
    notes = _CountedNotes()
    runtime, log = _runtime(tmp_path, session_notes=notes)
    try:
        result = await runtime.run_stateless(_profile(tmp_path), "once")
    finally:
        await runtime.close()
    assert result.text == "echo: once" and _noted(log, "new_session")
    assert notes.asked == [] and not (tmp_path / "sessions").exists()


async def test_the_length_limit_marks_the_result_truncated(tmp_path: Path) -> None:
    runtime, _ = _runtime(tmp_path)
    try:
        result = await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "max_tokens")
    finally:
        await runtime.close()
    assert result.truncated and result.stop_reason == "max_tokens" and result.text == "partial answer that stops"


async def test_images_go_with_the_prompt(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    try:
        await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "look", images=[PromptImage(data=b"\x89PNG", mime="image/png")])
    finally:
        await runtime.close()
    [prompted] = _noted(log, "prompt")
    assert prompted["text"] == "look" and prompted["images"] == [{"mimeType": "image/png", "bytes": 4}]


async def test_text_before_a_tool_call_is_progress_not_the_answer(tmp_path: Path) -> None:
    """The fake says nothing before its call, so this holds the rule on the
    accumulator directly: a remark before a call goes out as progress and the
    answer is what follows the last call."""
    from crucible.runtimes.acp.events import PromptTurn

    events: list[Any] = []
    turn = PromptTurn(ClaudeAdapter(), events.append)
    await turn.take({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Let me check."}})
    await turn.take({"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "engine: whoami", "rawInput": {}})
    await turn.take({"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"})
    await turn.take({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "It is you."}})
    result = turn.finish({"stopReason": "end_turn"})
    assert result.text == "It is you." and result.tool_calls == ["whoami"] and result.usage is None
    assert [e.text for e in events if isinstance(e, TextProgress)] == ["Let me check."]



async def test_a_call_that_arrives_already_failed_ends_where_it_began(tmp_path: Path) -> None:
    """A tool server that failed to start is announced as a call already
    over: it must not stay open as a step that never finishes."""
    from crucible.runtimes.acp.events import PromptTurn

    events: list[Any] = []
    turn = PromptTurn(ClaudeAdapter(), events.append)
    await turn.take({"sessionUpdate": "tool_call", "toolCallId": "m1", "title": "engine: startup", "status": "failed"})
    assert [type(e) for e in events] == [ToolStarted, ToolFinished]
    assert events[-1].is_error and not turn.tool_running


async def test_a_shared_pool_is_the_applications_to_start_and_close(tmp_path: Path) -> None:
    from crucible.runtimes.common.pool import SessionPool

    pool: SessionPool[Any] = SessionPool(capacity=2)
    runtime = AcpRuntime(
        ClaudeAdapter(program=str(_wrapper(tmp_path))), session_dir=str(tmp_path / "sessions"),
        homes_dir=str(tmp_path / "homes"), extra_env={"LLM_API_KEY": "k"}, pool=pool,
    )
    try:
        runtime.start()
        assert pool._reaper_task is None  # not this driver's to start
        result = await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "one")
        assert result.text == "echo: one" and pool.holds("assistant--c1") and runtime.stats().capacity == 2
        await runtime.close()
        assert pool.holds("assistant--c1")  # nor to close
    finally:
        await pool.close()
    assert not pool.holds("assistant--c1")


async def test_reset_asks_the_application_for_the_profile_of_an_agent_that_has_not_run_here(tmp_path: Path) -> None:
    notes = InMemorySessionNotes()  # the store both processes share
    runtime, log = _runtime(tmp_path, session_notes=notes)
    profile = _profile(tmp_path)
    try:
        await runtime.run_stateful(profile, "assistant--c1", "one")
    finally:
        await runtime.close()
    [opened] = _noted(log, "new_session")
    # A fresh process — the sessions CLI, the engine after a restart — knows
    # the agent's profile through the application alone.
    fresh, _ = _runtime(tmp_path, profile_of=lambda agent: profile if agent == "assistant" else None, session_notes=notes)
    try:
        assert await fresh.has_memory("assistant", "assistant--c1")
        await fresh.reset("assistant", "assistant--c1")
    finally:
        await fresh.close()
    assert [e["sessionId"] for e in _noted(log, "delete_session")] == [opened["sessionId"]]
    assert not await fresh.has_memory("assistant", "assistant--c1")
    assert await notes.session_note("assistant", "assistant--c1") is None


class _Person:
    """A UiBridge that answers as told, in order, and keeps what it was asked."""

    def __init__(self, *answers: UiOutcome) -> None:
        self.asked: list[tuple[str, UiRequest]] = []
        self._answers = list(answers)

    async def request(self, runtime_session_id: str, req: UiRequest) -> UiOutcome:
        self.asked.append((runtime_session_id, req))
        return self._answers.pop(0) if self._answers else UiOutcome(cancelled=True)


def _ask(*questions: dict[str, Any], **spec: Any) -> str:
    return "ask " + json.dumps({"questions": list(questions), **spec})


_WHICH_DB = {"question": "Which database?", "header": "DB", "options": ["Postgres", "SQLite"]}


async def test_a_question_the_model_asks_is_put_to_the_person_and_answered(tmp_path: Path) -> None:
    person = _Person(UiOutcome(value="SQLite"))
    runtime, log = _runtime(tmp_path, ui_bridge=person)
    profile = _profile(tmp_path, tools=("read", "ask_user_confirm"))
    try:
        result = await runtime.run_stateful(profile, "assistant--c1", _ask(_WHICH_DB))
    finally:
        await runtime.close()
    # The adapter is told forms can be filled, and the model has the tool.
    assert _noted(log, "initialize")[0]["clientCapabilities"]["elicitation"] == {"form": {}}
    assert "AskUserQuestion" in _noted(log, "new_session")[0]["meta"]["claudeCode"]["options"]["tools"]
    # One card in the conversation, in the question's words; the pick's value back.
    assert [(sid, req.method, req.title, req.options) for sid, req in person.asked] == [
        ("assistant--c1", "select", "Which database?", ("Postgres", "SQLite")),
    ]
    assert result.text == 'answered: {"action": "accept", "content": {"question_0": "SQLite"}}'


async def test_the_turn_s_clock_stands_while_the_person_answers(tmp_path: Path) -> None:
    class _Slow(_Person):
        async def request(self, runtime_session_id: str, req: UiRequest) -> UiOutcome:
            await asyncio.sleep(0.8)  # past the turn's timeout
            return await super().request(runtime_session_id, req)

    runtime, _ = _runtime(tmp_path, ui_bridge=_Slow(UiOutcome(value="Postgres")))
    profile = _profile(tmp_path, tools=("ask_user_confirm",), timeout=0.5)
    try:
        result = await runtime.run_stateful(profile, "assistant--c1", _ask(_WHICH_DB))
    finally:
        await runtime.close()
    assert result.text == 'answered: {"action": "accept", "content": {"question_0": "Postgres"}}'


async def test_each_field_of_a_form_is_a_question_of_its_own(tmp_path: Path) -> None:
    person = _Person(UiOutcome(value="Postgres"), UiOutcome(value="logs"), UiOutcome(confirmed=True))
    runtime, _ = _runtime(tmp_path, ui_bridge=person)
    profile = _profile(tmp_path, tools=("ask_user_confirm",))
    sources = {"question": "What to read?", "header": "Src", "options": ["logs", "metrics"], "multiSelect": True}
    try:
        result = await runtime.run_stateful(profile, "assistant--c1", _ask(_WHICH_DB, sources, flag="Go ahead?"))
    finally:
        await runtime.close()
    assert [(req.method, req.title or req.message) for _, req in person.asked] == [
        ("select", "Which database?"), ("select", "What to read?"), ("confirm", "Go ahead?"),
    ]
    assert json.loads(result.text.removeprefix("answered: ")) == {
        "action": "accept", "content": {"question_0": "Postgres", "question_1": ["logs"], "flag": True},
    }


async def test_a_form_is_declined_unless_the_person_answers_a_question_of_the_model_s(tmp_path: Path) -> None:
    declined = 'answered: {"action": "decline"}'
    # Nobody answers (the card timed out): declined, the model told so.
    person = _Person()
    runtime, _ = _runtime(tmp_path, ui_bridge=person)
    asking = _profile(tmp_path, tools=("ask_user_confirm",))
    try:
        assert (await runtime.run_stateful(asking, "assistant--c1", _ask(_WHICH_DB))).text == declined
        assert len(person.asked) == 1
        # A pick the form did not offer.
        person._answers.append(UiOutcome(value="MySQL"))
        assert (await runtime.run_stateful(asking, "assistant--c1", _ask(_WHICH_DB))).text == declined
        # The program's own question, of no call: not the person's to answer.
        assert (await runtime.run_stateful(asking, "assistant--c1", _ask(_WHICH_DB, tool=None))).text == declined
        # A call of a tool the profile does not allow.
        other = _profile(tmp_path, tools=("read",))
        assert (await runtime.run_stateful(other, "assistant--c2", _ask(_WHICH_DB))).text == declined
        # A run with no conversation has nobody to ask.
        assert (await runtime.run_stateless(asking, _ask(_WHICH_DB))).text == declined
    finally:
        await runtime.close()
    assert len(person.asked) == 2


async def test_without_a_person_to_ask_no_form_is_offered(tmp_path: Path) -> None:
    runtime, log = _runtime(tmp_path)
    profile = _profile(tmp_path, tools=("ask_user_confirm",))
    try:
        result = await runtime.run_stateful(profile, "assistant--c1", _ask(_WHICH_DB))
    finally:
        await runtime.close()
    assert "elicitation" not in _noted(log, "initialize")[0]["clientCapabilities"]
    assert result.text == 'answered: {"action": "decline"}'


async def test_under_gvisor_the_process_is_told_it_is_its_sandboxes_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside a gVisor sandbox the process is user 0; Claude Code refuses the
    mode that asks about nothing to a root that was not told it is sandboxed."""
    from crucible.confinement import GVisor, ProcessScope
    from crucible.runtimes.acp import runtime as driver

    seen: dict[str, Any] = {}
    real_spawn = driver.RuntimeProcess.spawn

    async def spawn(
        command: Sequence[str], *, env: Mapping[str, str], cwd: Path | None, scope: Any, mechanism: Any = None,
    ) -> Any:
        seen["env"], seen["mechanism"] = dict(env), mechanism
        return await real_spawn(command, env=env, cwd=cwd, scope=None)  # the fake runs unconfined

    monkeypatch.setattr(driver.RuntimeProcess, "spawn", spawn)

    class Scopes:
        async def scope_for(self, agent: str, session_id: str | None, *, cwd: str | None = None) -> ProcessScope:
            return ProcessScope(writable=(tmp_path / "scratch",))

        def release(self, agent: str, scope: ProcessScope) -> None:
            return

    mechanism = GVisor(work_dir=tmp_path / "sandboxes", program="/opt/runsc")
    runtime, _log = _runtime(tmp_path, scopes=Scopes(), mechanism=mechanism)
    try:
        assert (await runtime.run_stateful(_profile(tmp_path), "assistant--c1", "hello")).text == "echo: hello"
    finally:
        await runtime.close()
    assert seen["mechanism"] is mechanism
    assert seen["env"]["IS_SANDBOX"] == "1"


@pytest.mark.skipif(not os.environ.get("CRUCIBLE_TEST_RUNSC"), reason="CRUCIBLE_TEST_RUNSC names no runsc")
@pytest.mark.timeout(120)
async def test_under_gvisor_a_turn_runs_in_a_sandboxed_process(tmp_path: Path) -> None:
    """The real thing, with the fake as the program: started through the
    gVisor launcher, spoken to over its streams, and gone with its sandbox."""
    from crucible.confinement import GVisor, ProcessScope

    root = tmp_path.resolve()
    system = tuple(Path(p) for p in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc"))
    # The interpreter itself and the packages, named where they really are: a
    # virtual environment's link to it leads through directories that are not
    # in the scope, and in a sandbox those are not there to pass through.
    interpreter, packages = Path(sys.executable).resolve(), Path(sysconfig.get_paths()["purelib"]).resolve()
    python = (Path(sys.base_prefix).resolve(), packages, FAKE.parent)

    class Scopes:
        async def scope_for(self, agent: str, session_id: str | None, *, cwd: str | None = None) -> ProcessScope:
            scratch = root / "scratch"
            (scratch / "tmp").mkdir(parents=True, exist_ok=True)
            return ProcessScope(
                readable=(*system, *python, root / "bin", root / "agents"), writable=(scratch,),
                writable_files=(root / "fake.log",),
                env={"TMPDIR": str(scratch / "tmp"), "HOME": str(scratch)},
            )

        def release(self, agent: str, scope: ProcessScope) -> None:
            return

    (root / "fake.log").touch()
    mechanism = GVisor(work_dir=root / "sandboxes", program=os.environ["CRUCIBLE_TEST_RUNSC"], network="host")
    runtime, log = _runtime(root, scopes=Scopes(), mechanism=mechanism, env={"PYTHONPATH": str(packages)})
    (root / "bin" / "claude-agent-acp").write_text(f'#!/bin/sh\nexec "{interpreter}" "{FAKE}" "$@"\n', encoding="utf-8")
    try:
        assert (await runtime.run_stateful(_profile(root), "assistant--c1", "hello")).text == "echo: hello"
        # One sandbox, its launcher's: there while the process lives.
        assert len(list((root / "sandboxes").iterdir())) == 1
    finally:
        await runtime.close()
    assert log.read_text().strip()
    assert not list((root / "sandboxes").iterdir())
