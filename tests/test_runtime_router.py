"""The engine on two runtimes at once: ``impi/runtimes.py`` — the router over
the drivers, the profile built for the runtime an agent names, one pool for
both, a conversation forgotten the way its runtime forgets, and what is refused
rather than run other than its profile says."""

import asyncio
import dataclasses
from pathlib import Path

import pytest

from crucible.ports.agent.session_control import (
    MODE_REFUSED_NO_SESSION,
    MODE_REFUSED_OFF,
    ModeRefused,
)
from crucible.ports.chat.types import KIND_DM
from crucible.ports.entitlement import ModelNotAllowed
from crucible.runtimes.acp import AcpProfile, AcpRuntime
from crucible.runtimes.common.memory import conversation_memory_dir
from crucible.runtimes.common.session_notes import InMemorySessionNotes
from crucible.runtimes.pi.errors import PiHostError
from crucible.runtimes.pi.profiles import PiProfile
from crucible.runtimes.pi.runtime import PiRuntime
from crucible.store.sql import SqlStore
from crucible.testing.servers import free_port, serve_app
from impi.app import App, build_app
from impi.config import ImpiSettings as Settings
from impi.runtimes import (
    RuntimeRouter,
    kept_elsewhere_lookup,
    memory_forgetter,
    runtime_lookup,
)
from runtime_relay.config import HostConfig
from runtime_relay.server import RelayServer

ASSISTANT_YAML = """\
name: assistant
role: personal-assistant
runtime:
  provider: openai-codex
  model: gpt-5.5
  tools: [list_agents]
"""
CODER_YAML = """\
name: coder
role: coder
runtime:
  kind: claude
  model: sonnet
  tools: [read, list_agents]
"""


def _agents_dir(tmp_path: Path, **agents: str) -> Path:
    root = tmp_path / "agents-dir"
    for name, manifest in agents.items():
        agent_dir = root / "agents" / name
        agent_dir.mkdir(parents=True)
        (agent_dir / "agent.yaml").write_text(manifest, encoding="utf-8")
        (agent_dir / "SYSTEM.md").write_text(f"You are {name}.\n", encoding="utf-8")
    return root


def _settings(tmp_path: Path, agents: dict[str, str] | None = None, **over: object) -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        dotenv_path=str(tmp_path / "no-such.env"),
        agents_path=str(_agents_dir(tmp_path, **(agents or {"assistant": ASSISTANT_YAML, "coder": CODER_YAML}))),
        data_dir=str(tmp_path / "data"),
        mattermost_url="http://localhost:8065",
        mattermost_token="token",
        **over,
    )


async def _close(app: App) -> None:
    assert isinstance(app.sessions, SqlStore)
    await app.sessions.close()


async def test_two_agents_on_two_runtimes_share_one_engine_and_one_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    app = build_app(_settings(tmp_path))
    try:
        units = {unit.spec.name: unit for unit in app.units}
        assert set(units) == {"assistant", "coder"}
        assert isinstance(app.runtime, RuntimeRouter) and app.control is app.runtime
        pi, claude = app.runtime.driver_for("assistant"), app.runtime.driver_for("coder")
        assert isinstance(pi, PiRuntime) and isinstance(claude, AcpRuntime)
        assert app.runtime.driver_for("nobody") is pi  # an agent nobody knows runs on the default
        # One pool: the deployment's bounds are the machine's, not each runtime's.
        assert pi._pool is claude._pool and app.runtime.stats().capacity == 4
        # Both drivers prove their processes' sessions with the book the tool server checks.
        assert claude._proofs is pi._proofs and claude._proofs is not None
        # Each agent's profile is its runtime's.
        assistant, coder = units["assistant"].flow.profile, units["coder"].flow.profile
        assert isinstance(assistant, PiProfile) and assistant.model == "gpt-5.5"
        assert isinstance(coder, AcpProfile) and coder.model == "sonnet" and coder.adapter == "claude"
        assert coder.tools == ("read", "list_agents") and coder.config_dir == Path(app.settings.agents_path) / "agents" / "coder"
        # The pi process finds the HTTP door in its environment; the ACP
        # process is handed it as an MCP server instead, the same server and
        # the same agent token, nothing of it in its environment.
        assert {"TOOL_TOKEN", "TOOL_URL"} <= set(assistant.env) and assistant.env_files["TOOL_MANIFEST"]
        assert not {"TOOL_TOKEN", "TOOL_URL", "TOOL_MANIFEST"} & set(coder.env)
        assert coder.tool_door is not None and coder.tool_door.url == assistant.env["TOOL_URL"]
        assert app.tools is not None and "list_agents" in app.tools.allowlists["coder"]
        assert app.tools.door("coder") == coder.tool_door and coder.tool_door.token not in repr(coder)
        # The gateway's formatting hint reaches both the same way.
        assert coder.append_system_prompt == assistant.append_system_prompt
    finally:
        await _close(app)


async def test_a_question_about_an_agent_goes_to_its_runtime_and_a_live_turn_to_the_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    app = build_app(_settings(tmp_path))
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        assert not await app.runtime.has_memory("coder", "coder--c1") and await app.runtime.memory_updated_at("coder", "coder--c1") is None
        # The adapter's session is noted in the application's store, on the conversation's record.
        record, _ = await app.sessions.get_or_create("coder", "dm", "c1", KIND_DM)
        await app.sessions.note_resume_id("coder", record.runtime_session_id, "sess-1")
        assert await app.runtime.has_memory("coder", "coder--c1") and await app.runtime.memory_updated_at("coder", "coder--c1")
        # Nothing to forget on the adapter's side — it is not installed here — and the note goes.
        await app.runtime.reset("coder", "coder--c1")
        assert await app.sessions.session_note("coder", "coder--c1") is None
        assert await app.runtime.drop_agent_sessions("coder") == 0
        assert await app.runtime.drop_session("coder", "coder--c1") is False
        assert await app.runtime.drop_session("assistant", "assistant--c1") is False
        assert await app.runtime.cancel("coder--c1") is False and await app.runtime.join_turn("coder--c1", "x") is False
        async with app.runtime.human_wait("coder--c1"):
            pass
        assert app.runtime.stats().alive == 0
    finally:
        await _close(app)


async def test_narrowing_is_the_drivers_and_the_acp_driver_refuses_what_it_cannot_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    app = build_app(_settings(tmp_path))
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        units = {unit.spec.name: unit for unit in app.units}
        coder, assistant = units["coder"].flow.profile, units["assistant"].flow.profile
        env = {"TOOL_TOKEN": "t", "TOOL_URL": "u", "TOOL_MANIFEST": "m", "AGENT_FILES_DIR": "/files"}
        narrowed = app.runtime.narrow(coder, tools={"read"}, instructions="Be brief.", env=env, deferred=("list_agents",))
        assert isinstance(narrowed, AcpProfile) and narrowed.tools == ("read",) and narrowed.env == {"AGENT_FILES_DIR": "/files"}
        assert narrowed.append_system_prompt.endswith("Be brief.")
        on_model = app.runtime.narrow(coder, tools=None, instructions="", env=None, model="anthropic/opus")
        assert isinstance(on_model, AcpProfile) and on_model.model == "opus"
        with pytest.raises(ModelNotAllowed, match="calls anthropic alone"):
            app.runtime.narrow(coder, tools=None, instructions="", env=None, model="openai/gpt-5.5")
        with pytest.raises(ModelNotAllowed, match="engine's proxy"):
            app.runtime.narrow(coder, tools=None, instructions="", env={"RUNTIME_MODEL_PROXY": "http://x"}, model="anthropic/opus")
        with pytest.raises(ModelNotAllowed, match="fallback models"):
            app.runtime.narrow(coder, tools=None, instructions="", env=None, fallback_models=("anthropic/haiku",))
        # A pi profile goes the pi way, door variables and all.
        pi_narrowed = app.runtime.narrow(assistant, tools={"list_agents"}, instructions="", env=env, model="openai/gpt-5.5")
        assert isinstance(pi_narrowed, PiProfile) and pi_narrowed.env["TOOL_TOKEN"] == "t" and pi_narrowed.model == "gpt-5.5"
        with pytest.raises(TypeError, match="no runtime driver"):
            app.runtime.runtime_of_profile(object())  # type: ignore[arg-type]
    finally:
        await _close(app)


async def test_an_agent_asking_for_what_its_runtime_has_not_is_not_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    settings = _settings(tmp_path, {"assistant": ASSISTANT_YAML, "coder": CODER_YAML + "  loop_guard: true\n  thinking: minimal\n"})
    app = build_app(settings)
    try:
        assert [unit.spec.name for unit in app.units] == ["assistant"]
        assert "agent coder is not started: agent coder: runtime.loop_guard is not available on this runtime" in caplog.text
        assert "runtime.thinking 'minimal' is not available on this runtime" in caplog.text
    finally:
        await _close(app)


async def test_session_control_is_refused_on_pi_and_answered_by_each_agents_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    monkeypatch.setenv("AGENTS_MM_TOKEN__PIPER", "piper-token")
    settings = _settings(tmp_path, {
        "assistant": ASSISTANT_YAML, "coder": CODER_YAML + "  session_control: true\n",
        "piper": ASSISTANT_YAML.replace("name: assistant", "name: piper") + "  session_control: true\n",
    })
    app = build_app(settings)
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        units = {unit.spec.name: unit for unit in app.units}
        assert set(units) == {"assistant", "coder"}
        assert "agent piper is not started" in caplog.text and "this runtime has no session modes" in caplog.text
        coder, assistant = units["coder"].flow.profile, units["assistant"].flow.profile
        assert isinstance(coder, AcpProfile) and coder.session_control
        assert app.runtime.passes_commands(coder) and not app.runtime.passes_commands(assistant)
        # Asked of the agent's driver: no live session of the coder's, no modes on pi.
        with pytest.raises(ModeRefused) as no_session:
            await app.runtime.set_mode("coder", "coder--c1", "acceptEdits")
        with pytest.raises(ModeRefused) as on_pi:
            await app.runtime.set_mode("assistant", "assistant--c1", "acceptEdits")
        assert no_session.value.code == MODE_REFUSED_NO_SESSION and on_pi.value.code == MODE_REFUSED_OFF
    finally:
        await _close(app)


async def test_the_deployments_default_runtime_is_every_unnamed_agents(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path, {"assistant": ASSISTANT_YAML.replace("  provider: openai-codex\n  model: gpt-5.5\n", "")}, default_runtime="claude"))
    try:
        [unit] = app.units
        assert isinstance(unit.flow.profile, AcpProfile) and unit.spec.runtime == "claude"
        assert isinstance(app.runtime, RuntimeRouter) and isinstance(app.runtime.driver_for("assistant"), AcpRuntime)
    finally:
        await _close(app)


async def test_the_deployments_default_provider_and_model_are_its_default_runtimes_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """DEFAULT_PROVIDER/DEFAULT_MODEL describe the default runtime's backend: a
    pi deployment on openai does not hand its provider to a claude agent, which
    runs on its runtime's own default instead of being refused for a provider
    it never asked for. A provider the profile itself names is still checked."""
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    agents = {"assistant": ASSISTANT_YAML.replace("  provider: openai-codex\n  model: gpt-5.5\n", ""),
              "coder": CODER_YAML.replace("  model: sonnet\n", "")}
    app = build_app(_settings(tmp_path, agents, default_provider="openai-codex", default_model="gpt-5.5"))
    try:
        units = {unit.spec.name: unit for unit in app.units}
        assert set(units) == {"assistant", "coder"}
        assistant, coder = units["assistant"].flow.profile, units["coder"].flow.profile
        assert isinstance(assistant, PiProfile) and (assistant.provider, assistant.model) == ("openai-codex", "gpt-5.5")
        assert isinstance(coder, AcpProfile) and coder.model is None
    finally:
        await _close(app)
    named = {"assistant": ASSISTANT_YAML, "coder": CODER_YAML + "  provider: openai-codex\n"}
    app = build_app(_settings(tmp_path / "named", named))
    try:
        assert [unit.spec.name for unit in app.units] == ["assistant"]
        assert "runtime.provider 'openai-codex': this runtime calls anthropic alone (leave it out, or name it)" in caplog.text
    finally:
        await _close(app)


def test_an_agent_on_another_runtime_with_a_container_of_its_own_is_not_started_and_the_rest_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """One agent's container token left behind after a move to claude keeps
    that agent from starting — not the engine, and not its pi agents."""
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    monkeypatch.setenv("AGENTS_HOST_TOKEN__CODER", "host-token")
    app = build_app(_settings(tmp_path, agent_hosts_enabled=True))
    try:
        assert [unit.spec.name for unit in app.units] == ["assistant"]
        assert "agent coder is not started: it runs on claude, which cannot run in a container of its own yet" in caplog.text
    finally:
        asyncio.run(_close(app))


def test_an_agent_on_another_runtime_is_not_told_to_sync_into_a_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """`impi agent sync` gives a claude agent no container, so the start does
    not tell the operator to run it for one; a pi agent without one is told."""
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    app = build_app(_settings(tmp_path, agent_hosts_enabled=True))
    try:
        assert "agent assistant has no container of its own yet" in caplog.text
        assert "agent coder has no container" not in caplog.text
    finally:
        asyncio.run(_close(app))


async def test_an_agent_is_asked_of_the_runtime_it_runs_on_when_a_reload_could_not_move_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pi agent edited to claude with what claude has not (a pi provider)
    keeps running on pi after the reload: its conversations' memory is still
    pi's to answer for, not the runtime its profile on disk now names — or
    every turn would replay the history into a session that has it."""
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    settings = _settings(tmp_path)
    app = build_app(settings)
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        memory = conversation_memory_dir(settings.resolved_session_dir, "assistant", "assistant--c1")
        memory.mkdir(parents=True)
        (memory / "2026-12-01T00-00-00_assistant--c1.jsonl").write_text("{}")
        manifest = Path(settings.agents_path) / "agents" / "assistant" / "agent.yaml"
        manifest.write_text(ASSISTANT_YAML.replace("runtime:\n", "runtime:\n  kind: claude\n"))
        await app.reloader.reload({})
        unit = next(u for u in app.units if u.spec.name == "assistant")
        assert isinstance(unit.flow.profile, PiProfile)  # kept its config
        assert isinstance(app.runtime.driver_for("assistant"), PiRuntime)
        assert await app.runtime.has_memory("assistant", "assistant--c1") is True
        assert await app.runtime.memory_updated_at("assistant", "assistant--c1") is not None
    finally:
        await _close(app)


async def test_a_reset_on_another_runtime_forgets_the_session_note_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claude agent's conversation noted in the store, the agent moved to
    pi and its conversation reset there, the agent moved back: nothing is
    resumed — pi keeps no note, so the router forgets it."""
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    settings = _settings(tmp_path)
    app = build_app(settings)
    manifest = Path(settings.agents_path) / "agents" / "coder" / "agent.yaml"
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        record, _ = await app.sessions.get_or_create("coder", "dm", "c1", KIND_DM)
        await app.sessions.note_resume_id("coder", record.runtime_session_id, "sess-1")
        manifest.write_text(ASSISTANT_YAML.replace("name: assistant", "name: coder"))
        await app.reloader.reload({})
        assert isinstance(app.runtime.driver_for("coder"), PiRuntime)
        await app.runtime.reset("coder", record.runtime_session_id)
        manifest.write_text(CODER_YAML)
        await app.reloader.reload({})
        assert isinstance(app.runtime.driver_for("coder"), AcpRuntime)
        assert await app.sessions.session_note("coder", record.runtime_session_id) is None
        assert not await app.runtime.has_memory("coder", record.runtime_session_id)
    finally:
        await _close(app)


async def test_outside_the_engine_a_conversation_is_forgotten_the_way_its_runtime_forgets(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    specs = {spec.name: spec for spec in _specs(settings)}
    assert {name: spec.runtime for name, spec in specs.items()} == {"assistant": "pi", "coder": "claude"}
    notes = InMemorySessionNotes()
    forget = memory_forgetter(settings, spec_of=specs.get, session_notes=notes)
    memory = settings.resolved_session_dir / "assistant" / "assistant--c1" / "2026-01-01T00-00_assistant--c1.jsonl"
    memory.parent.mkdir(parents=True)
    memory.write_text("{}")
    await notes.note_resume_id("assistant", "assistant--c1", "sess-0")
    await forget("assistant", "assistant--c1")
    assert not memory.exists()
    # A note an adapter's driver wrote before the agent moved to pi goes too.
    assert await notes.session_note("assistant", "assistant--c1") is None
    # The adapter's conversation: nothing noted for it, so nothing is asked of a
    # process — and what pi kept there before the agent moved goes with the
    # directory.
    note = settings.resolved_session_dir / "coder" / "coder--c1"
    note.mkdir(parents=True)
    (note / "2026-01-01T00-00_coder--c1.jsonl").write_text("{}")
    await forget("coder", "coder--c1")
    assert not note.exists()
    # One the store notes a session of: the adapter is asked (here it is not
    # installed, which is said), and the note goes whatever it answered.
    await notes.note_resume_id("coder", "coder--c2", "sess-1")
    await notes.note_session_mode("coder", "coder--c2", "acceptEdits")
    await forget("coder", "coder--c2")
    assert await notes.session_note("coder", "coder--c2") is None


def test_the_runtime_word_is_read_live_from_the_specs() -> None:
    specs = {"a": dataclasses.replace(_blank_spec(), runtime="claude")}
    runtime_of = runtime_lookup(specs.get)
    assert runtime_of("a") == "claude" and runtime_of("b") is None
    specs["a"] = dataclasses.replace(specs["a"], runtime="pi")
    assert runtime_of("a") == "pi"


def _blank_spec():
    from crucible.ports.agent import AgentSpec

    return AgentSpec(name="a", display_name="A", role="r", description="", profile_dir=Path("agents/a"))


# --- the startup report on claude agents, and signing one in -------------------------


def _staged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from crucible.runtimes.acp.testing import FAKE_CLAUDE_CLI, staged_claude_adapter

    root = staged_claude_adapter(tmp_path / "stage", monkeypatch, cli=FAKE_CLAUDE_CLI)
    return root / ".bin" / "claude-agent-acp"


def test_the_report_says_how_each_claude_agent_gets_in_and_warns_about_the_rest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from impi.runtimes import claude_report

    adapter = _staged(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTS_LLM_API_KEY__SCRIBE", "sk-scribe")
    agents = {"assistant": ASSISTANT_YAML, "coder": CODER_YAML, "scribe": CODER_YAML.replace("coder", "scribe")}
    settings = _settings(tmp_path, agents, claude_acp_bin=str(adapter))
    specs = {spec.name: spec for spec in _specs(settings)}
    # Nobody signed in, one key: the key is said, the other agent is warned about with the fix.
    lines, warnings = claude_report(settings, list(specs.values()), join_running_turns=False)
    assert lines == [f"runtime claude: {adapter} 0.115.0; scribe: an API key"]
    assert warnings == [
        "coder is not signed in — run: impi runtime login coder (or hand it a key: LLM_API_KEY, or AGENTS_LLM_API_KEY__CODER)",
    ]
    # A subscription login in the agent's home: said with its tier, and warned about once for what it means.
    home = settings.resolved_homes_dir / "coder" / "claude"
    (home / ".credentials.json").write_text("{}")
    lines, warnings = claude_report(settings, list(specs.values()), join_running_turns=True)
    assert lines[0] == f"runtime claude: {adapter} 0.115.0; coder: a Claude subscription (max); scribe: an API key"
    assert lines[1].startswith("JOIN_RUNNING_TURNS: a message during a claude agent's turn joins it only where")
    assert len(warnings) == 1 and warnings[0].endswith("(an API key carries neither): coder")
    assert "rather than an API agreement" in warnings[0] and "that person's email in the model's context" in warnings[0]
    assert "nobody@example.invalid" not in " ".join(lines + warnings)  # whose account it is stays in the home
    # No claude agents: nothing said. No adapter: one warning naming the setting.
    assert claude_report(settings, [specs["assistant"]], join_running_turns=True) == ([], [])
    gone = settings.model_copy(update={"claude_acp_bin": "no-such-adapter"})
    assert claude_report(gone, list(specs.values()), join_running_turns=False) == (
        [], ["runtime claude: no-such-adapter is not installed, or not on PATH (CLAUDE_ACP_BIN) — coder, scribe will not answer"],
    )


def _specs(settings: Settings):
    from crucible.skills import SkillLibrary
    from impi.profiles import open_profile_stores

    user_store, engine_store = open_profile_stores(settings, SkillLibrary(settings.resolved_skills_path))
    return user_store.list()


def test_signing_in_runs_the_clis_login_in_the_agents_home_and_nowhere_else(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from impi.runtimes import login_command

    adapter = _staged(tmp_path, monkeypatch)
    monkeypatch.setenv("LLM_API_KEY", "sk-deployment")
    settings = _settings(tmp_path, claude_acp_bin=str(adapter))
    argv, env, home = login_command(settings, "coder", "claude")
    assert argv == [str(adapter.parent.parent / "@anthropic-ai" / "claude-agent-sdk-linux-x64" / "claude"), "auth", "login"]
    assert home == settings.resolved_homes_dir / "coder" / "claude" and home.is_dir() and (home.stat().st_mode & 0o777) == 0o700
    assert env["CLAUDE_CONFIG_DIR"] == str(home) and env["DISABLE_TELEMETRY"] == "1"
    # The deployment's key is not what a sign-in is for: the login is the person's own.
    assert "ANTHROPIC_API_KEY" not in env and env["PATH"]


async def test_outside_the_engine_an_agent_in_its_own_container_is_asked_what_it_keeps_and_to_forget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sessions CLI reaches an agent's container the way the engine does —
    its host's address and token from the deployment's settings — and asks it
    what it remembers and to forget a conversation; an agent in the engine has
    nothing to ask."""
    relay_sessions = tmp_path / "relay-sessions"
    (relay_sessions / "assistant--c1").mkdir(parents=True)
    (relay_sessions / "assistant--c1" / "2026-01-01_assistant--c1.jsonl").write_text("{}")
    config = HostConfig(
        agent="assistant", token="host-token", profile_dir=tmp_path, library_dir=None,
        session_dir=relay_sessions, work_dir=tmp_path / "work", runtime_bin="pi", extensions=(), port=0,
    )
    runner, port = await serve_app(RelayServer(config).app())
    monkeypatch.setenv("AGENTS_HOST_TOKEN__ASSISTANT", "host-token")
    monkeypatch.setenv("AGENTS_HOST_URL__ASSISTANT", f"http://127.0.0.1:{port}")
    settings = _settings(tmp_path, agent_hosts_enabled=True)
    specs = {spec.name: spec for spec in _specs(settings)}
    try:
        kept_elsewhere = kept_elsewhere_lookup(settings)
        assert await kept_elsewhere("assistant") == {"assistant--c1"}
        assert await kept_elsewhere("coder") is None
        await memory_forgetter(settings, spec_of=specs.get, session_notes=InMemorySessionNotes())("assistant", "assistant--c1")
        assert not (relay_sessions / "assistant--c1").exists()
        assert await kept_elsewhere("assistant") == frozenset()
    finally:
        await runner.cleanup()


async def test_outside_the_engine_a_removed_agents_conversations_are_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent whose profile is gone has no container to ask, as in the engine
    — the token left in the settings notwithstanding — so its conversations
    still go; one with a profile still has its container asked."""
    nobody = f"http://127.0.0.1:{free_port()}"
    for agent in ("GONE", "ASSISTANT"):
        monkeypatch.setenv(f"AGENTS_HOST_TOKEN__{agent}", "host-token")
        monkeypatch.setenv(f"AGENTS_HOST_URL__{agent}", nobody)
    settings = _settings(tmp_path, agent_hosts_enabled=True)
    specs = {spec.name: spec for spec in _specs(settings)}
    forget = memory_forgetter(settings, spec_of=specs.get, session_notes=InMemorySessionNotes())
    gone = conversation_memory_dir(settings.resolved_session_dir, "gone", "gone--c1")
    gone.mkdir(parents=True)
    (gone / "2026-01-01_gone--c1.jsonl").write_text("{}")
    await forget("gone", "gone--c1")
    assert not gone.exists()
    with pytest.raises(PiHostError, match="not reachable"):
        await forget("assistant", "assistant--c1")


# --- an agent on codex -----------------------------------------------------------------

SCRIBE_YAML = """\
name: scribe
role: scribe
runtime:
  kind: codex
  model: gpt-6-luna
  system_prompt: append
  tools: [edit, list_agents]
"""


async def test_three_runtimes_behind_one_router_each_agent_on_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from crucible.runtimes.acp import CodexAdapter

    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    monkeypatch.setenv("AGENTS_MM_TOKEN__SCRIBE", "scribe-token")
    app = build_app(_settings(tmp_path, {"assistant": ASSISTANT_YAML, "coder": CODER_YAML, "scribe": SCRIBE_YAML}))
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        units = {unit.spec.name: unit for unit in app.units}
        assert set(units) == {"assistant", "coder", "scribe"}
        scribe, coder = units["scribe"].flow.profile, units["coder"].flow.profile
        assert isinstance(scribe, AcpProfile) and (scribe.adapter, scribe.provider, scribe.model) == ("codex", "openai", "gpt-6-luna")
        assert isinstance(coder, AcpProfile) and (coder.adapter, coder.provider) == ("claude", "anthropic")
        # Its own driver, over the same pool, asked about its conversations by its profile.
        codex_driver, claude_driver = app.runtime.driver_for("scribe"), app.runtime.driver_for("coder")
        assert isinstance(codex_driver, AcpRuntime) and isinstance(codex_driver._adapter, CodexAdapter)
        assert isinstance(claude_driver, AcpRuntime) and codex_driver is not claude_driver
        assert codex_driver._pool is claude_driver._pool
        assert app.runtime.runtime_of_profile(scribe) == "codex" and app.runtime.runtime_of_profile(coder) == "claude"
        assert codex_driver._adapter.program == app.settings.codex_acp_bin
        # The door on the profile, its variables out of the process, as for claude.
        assert scribe.tool_door is not None and not {"TOOL_TOKEN", "TOOL_URL", "TOOL_MANIFEST"} & set(scribe.env)
        on_model = app.runtime.narrow(scribe, tools=None, instructions="", env=None, model="openai/gpt-6.3-astra")
        assert isinstance(on_model, AcpProfile) and on_model.model == "gpt-6.3-astra"
        with pytest.raises(ModelNotAllowed, match="calls openai alone"):
            app.runtime.narrow(scribe, tools=None, instructions="", env=None, model="anthropic/opus")
    finally:
        await _close(app)


async def test_a_codex_agent_asking_for_what_codex_has_not_is_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__SCRIBE", "scribe-token")
    broken = SCRIBE_YAML.replace("  system_prompt: append\n", "").replace("[edit, list_agents]", "[read, edit]")
    app = build_app(_settings(tmp_path, {"assistant": ASSISTANT_YAML, "scribe": broken}))
    try:
        assert [unit.spec.name for unit in app.units] == ["assistant"]
        assert "agent scribe is not started: agent scribe: runtime.tools 'read' has no tool on this runtime" in caplog.text
        assert "runtime.system_prompt 'override' is not available on this runtime" in caplog.text
    finally:
        await _close(app)


def test_a_codex_agent_with_a_container_of_its_own_is_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__SCRIBE", "scribe-token")
    monkeypatch.setenv("AGENTS_HOST_TOKEN__SCRIBE", "host-token")
    app = build_app(_settings(tmp_path, {"assistant": ASSISTANT_YAML, "scribe": SCRIBE_YAML}, agent_hosts_enabled=True))
    try:
        assert [unit.spec.name for unit in app.units] == ["assistant"]
        assert "agent scribe is not started: it runs on codex, which cannot run in a container of its own yet" in caplog.text
    finally:
        asyncio.run(_close(app))


async def test_outside_the_engine_a_codex_conversation_is_forgotten_on_its_adapter(tmp_path: Path) -> None:
    settings = _settings(tmp_path, {"scribe": SCRIBE_YAML})
    specs = {spec.name: spec for spec in _specs(settings)}
    forget = memory_forgetter(settings, spec_of=specs.get, session_notes=InMemorySessionNotes())
    note = settings.resolved_session_dir / "scribe" / "scribe--c1"
    note.mkdir(parents=True)
    (note / "leftover.jsonl").write_text("{}")
    await forget("scribe", "scribe--c1")
    assert not note.exists()
    assert runtime_lookup(specs.get)("scribe") == "codex"


def _codex_adapter_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from crucible.runtimes.acp.testing import FAKE_CODEX_CLI, staged_codex_adapter

    root = staged_codex_adapter(tmp_path / "stage-codex", monkeypatch, cli=FAKE_CODEX_CLI)
    return root / ".bin" / "codex-acp"


def test_the_report_says_how_each_codex_agent_gets_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from impi.runtimes import codex_report

    adapter = _codex_adapter_bin(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTS_LLM_API_KEY__KEYED", "sk-keyed")
    agents = {"assistant": ASSISTANT_YAML, "scribe": SCRIBE_YAML, "keyed": SCRIBE_YAML.replace("scribe", "keyed")}
    settings = _settings(tmp_path, agents, codex_acp_bin=str(adapter))
    specs = {spec.name: spec for spec in _specs(settings)}
    lines, warnings = codex_report(settings, list(specs.values()), join_running_turns=False)
    assert lines == [f"runtime codex: {adapter} 2.16.1; keyed: an API key"]
    assert warnings == [
        "scribe is not signed in — run: impi runtime login scribe (or hand it a key: LLM_API_KEY, or AGENTS_LLM_API_KEY__SCRIBE)",
    ]
    (settings.resolved_homes_dir / "scribe" / "codex" / "auth.json").write_text("chatgpt")
    lines, warnings = codex_report(settings, list(specs.values()), join_running_turns=True)
    assert lines[0] == f"runtime codex: {adapter} 2.16.1; keyed: an API key; scribe: a ChatGPT sign-in"
    assert lines[1].startswith("JOIN_RUNNING_TURNS: a message during a codex agent's turn")
    assert len(warnings) == 1 and warnings[0].startswith("signed in with a personal ChatGPT account") and warnings[0].endswith(": scribe")
    assert codex_report(settings, [specs["assistant"]], join_running_turns=True) == ([], [])
    # A sign-in beside a key: codex takes the sign-in, so the key is said to be idle.
    (settings.resolved_homes_dir / "keyed" / "codex").mkdir(parents=True, exist_ok=True)
    (settings.resolved_homes_dir / "keyed" / "codex" / "auth.json").write_text("chatgpt")
    _, warnings = codex_report(settings, [specs["keyed"]], join_running_turns=False)
    assert warnings[0] == (
        "keyed has both a ChatGPT sign-in and a key: codex uses the sign-in and never the key — remove one of the two"
    )
    # A key it stored earlier, none handed now: it goes at the next start.
    (settings.resolved_homes_dir / "scribe" / "codex" / "auth.json").write_text("key")
    _, warnings = codex_report(settings, [specs["scribe"]], join_running_turns=False)
    assert warnings == [
        "scribe holds a key it signed in with earlier, but none is handed to it now: the stored key is dropped at "
        "its next start — hand it a key (LLM_API_KEY, or AGENTS_LLM_API_KEY__SCRIBE) or run: impi runtime login scribe",
    ]
    gone = settings.model_copy(update={"codex_acp_bin": "no-such-adapter"})
    assert codex_report(gone, list(specs.values()), join_running_turns=False) == (
        [], ["runtime codex: no-such-adapter is not installed, or not on PATH (CODEX_ACP_BIN) — keyed, scribe will not answer"],
    )


def test_signing_a_codex_agent_in_runs_codexs_login_in_its_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from impi.runtimes import login_command

    adapter = _codex_adapter_bin(tmp_path, monkeypatch)
    settings = _settings(tmp_path, codex_acp_bin=str(adapter))
    cli = str(adapter.parent.parent / "@openai" / "codex" / "bin" / "codex.js")
    for name in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.platform", "linux")
    argv, env, home = login_command(settings, "scribe", "codex")
    # No browser opens from a container: a code to type at OpenAI's page.
    assert argv == [cli, "login", "--device-auth"]
    assert home == settings.resolved_homes_dir / "scribe" / "codex" and (home.stat().st_mode & 0o777) == 0o700
    assert env["CODEX_HOME"] == str(home) and env["PATH"]
    monkeypatch.setenv("DISPLAY", ":0")
    assert login_command(settings, "scribe", "codex")[0] == [cli, "login"]
    with pytest.raises(ValueError, match="not signed in by itself"):
        login_command(settings, "assistant", "pi")


def test_a_fresh_codex_profile_is_one_codex_runs(tmp_path: Path) -> None:
    """`impi agent add --runtime codex` scaffolds what codex takes: no file
    reading or shell, SYSTEM.md after Codex's own prompt — the profile builds."""
    from crucible.profiles import FsProfileStore
    from crucible.runtimes.acp import CodexAdapter, build_acp_profile
    from impi.provisioning import write_agent_profile
    from impi.runtimes import profile_scaffold

    agents = tmp_path / "agents-dir"
    write_agent_profile(agents, name="scribe", role="scribe", runtime="codex", scaffold=profile_scaffold("codex"))
    write_agent_profile(agents, name="coder", role="coder", runtime="claude", scaffold=profile_scaffold("claude"))
    store = FsProfileStore(str(agents), library=None, runtimes=("pi", "claude", "codex"))
    scribe, coder = store.get("scribe"), store.get("coder")
    assert (scribe.runtime, scribe.tools, scribe.system_prompt_mode) == ("codex", ("write",), "append")
    assert build_acp_profile(scribe, adapter=CodexAdapter()).tools == ("write",)
    assert (coder.tools, coder.system_prompt_mode) == (("read", "write", "bash"), "override")


def _staged_antigravity(tmp_path: Path) -> Path:
    program = tmp_path / "agy"
    program.write_text("#!/bin/sh\necho 1.5.32\n")
    program.chmod(0o755)
    return program


def test_the_report_says_how_each_antigravity_agent_gets_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from crucible.runtimes.acp.adapters import antigravity
    from impi.runtimes import antigravity_report

    program = _staged_antigravity(tmp_path)
    monkeypatch.setenv("AGENTS_LLM_API_KEY__KEYED", "k-keyed")
    yaml = SCRIBE_YAML.replace("codex", "antigravity").replace("append", "override")
    agents = {"assistant": ASSISTANT_YAML, "scribe": yaml, "keyed": yaml.replace("scribe", "keyed")}
    settings = _settings(tmp_path, agents, antigravity_bin=str(program))
    specs = _specs(settings)
    lines, warnings = antigravity_report(settings, specs, join_running_turns=False)
    assert lines == [f"runtime antigravity: {program} 1.5.32; keyed: an API key"]
    assert warnings == [
        "scribe is not signed in — run: impi runtime login scribe (or hand it a key: LLM_API_KEY, or AGENTS_LLM_API_KEY__SCRIBE)",
    ]
    login = settings.resolved_homes_dir / "scribe" / "antigravity" / antigravity.LOGIN_FILE
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_text("login")
    lines, warnings = antigravity_report(settings, specs, join_running_turns=True)
    assert "scribe: a Google sign-in" in lines[0] and lines[1].startswith("JOIN_RUNNING_TURNS: a message during an antigravity agent's turn")
    assert len(warnings) == 1 and warnings[0].startswith("signed in with a personal Google account") and warnings[0].endswith(": scribe")
    gone = settings.model_copy(update={"antigravity_bin": "no-such-program"})
    _, warnings = antigravity_report(gone, specs, join_running_turns=False)
    assert warnings == ["runtime antigravity: no-such-program is not installed, or not on PATH (ANTIGRAVITY_BIN) — keyed, scribe will not answer"]


def test_signing_an_antigravity_agent_in_keeps_the_login_in_its_home(tmp_path: Path) -> None:
    from impi.runtimes import login_command

    settings = _settings(tmp_path, antigravity_bin="agy")
    argv, env, home = login_command(settings, "scribe", "antigravity")
    assert argv == ["agy", "login", "--no-browser"] and home == settings.resolved_homes_dir / "scribe" / "antigravity"
    assert env["HOME"] == str(home) and env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/nonexistent" and env["PATH"]


def test_a_fresh_antigravity_profile_is_one_it_runs(tmp_path: Path) -> None:
    from crucible.profiles import FsProfileStore
    from crucible.runtimes.acp import AntigravityAdapter, build_acp_profile
    from impi.provisioning import write_agent_profile
    from impi.runtimes import profile_scaffold

    agents = tmp_path / "agents-dir"
    write_agent_profile(agents, name="scribe", role="scribe", runtime="antigravity", scaffold=profile_scaffold("antigravity"))
    scribe = FsProfileStore(str(agents), library=None, runtimes=("pi", "antigravity")).get("scribe")
    assert build_acp_profile(scribe, adapter=AntigravityAdapter()).tools == ("read", "write")
