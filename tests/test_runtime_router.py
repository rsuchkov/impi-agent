"""The engine on two runtimes at once: ``impi/runtimes.py`` — the router over
the drivers, the profile built for the runtime an agent names, one pool for
both, a conversation forgotten the way its runtime forgets, and what is refused
rather than run other than its profile says."""

import dataclasses
from pathlib import Path

import pytest

from crucible.ports.entitlement import ModelNotAllowed
from crucible.runtimes.acp import AcpProfile, AcpRuntime
from crucible.runtimes.pi.profiles import PiProfile
from crucible.runtimes.pi.runtime import PiRuntime
from crucible.store.sqlite import SqliteSessionStore
from impi.app import App, build_app
from impi.config import ImpiSettings as Settings
from impi.runtimes import RuntimeRouter, kind_lookup, memory_forgetter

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


def _close(app: App) -> None:
    assert isinstance(app.sessions, SqliteSessionStore)
    app.sessions.close_sync()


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
        assert claude._tools is app.tool_runner  # the engine's tools, served on the adapter's connection
        # Each agent's profile is its runtime's.
        assistant, coder = units["assistant"].flow.profile, units["coder"].flow.profile
        assert isinstance(assistant, PiProfile) and assistant.model == "gpt-5.5"
        assert isinstance(coder, AcpProfile) and coder.model == "sonnet" and coder.adapter == "claude"
        assert coder.tools == ("read", "list_agents") and coder.config_dir == Path(app.settings.agents_path) / "agents" / "coder"
        # The ACP process is handed no HTTP door: no token, no manifest, no URL
        # — the pi process is; what the engine hands either way stays.
        assert {"TOOL_TOKEN", "TOOL_URL"} <= set(assistant.env) and assistant.env_files["TOOL_MANIFEST"]
        assert not {"TOOL_TOKEN", "TOOL_URL", "TOOL_MANIFEST"} & set(coder.env)
        assert app.tools is not None and "list_agents" in app.tools.allowlists["coder"]
        # The gateway's formatting hint reaches both the same way.
        assert coder.append_system_prompt == assistant.append_system_prompt
    finally:
        _close(app)


async def test_a_question_about_an_agent_goes_to_its_runtime_and_a_live_turn_to_the_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    app = build_app(_settings(tmp_path))
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        assert not app.runtime.has_memory("coder", "coder--c1") and app.runtime.memory_updated_at("coder", "coder--c1") is None
        # Nothing to forget: the adapter is not started for it, the note goes.
        await app.runtime.reset("coder", "coder--c1")
        assert await app.runtime.drop_agent_sessions("coder") == 0
        assert await app.runtime.cancel("coder--c1") is False and await app.runtime.join_turn("coder--c1", "x") is False
        async with app.runtime.human_wait("coder--c1"):
            pass
        assert app.runtime.stats().alive == 0
    finally:
        _close(app)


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
            app.runtime.kind_of_profile(object())  # type: ignore[arg-type]
    finally:
        _close(app)


async def test_an_agent_asking_for_what_its_runtime_has_not_is_not_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    settings = _settings(tmp_path, {"assistant": ASSISTANT_YAML, "coder": CODER_YAML + "  loop_guard: true\n  thinking: minimal\n"})
    app = build_app(settings)
    try:
        assert [unit.spec.name for unit in app.units] == ["assistant"]
        assert "agent coder is not started: agent coder: runtime.loop_guard is not available on this runtime" in caplog.text
        assert "runtime.thinking 'minimal' is not available on this runtime" in caplog.text
    finally:
        _close(app)


async def test_the_deployments_default_runtime_is_every_unnamed_agents(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path, {"assistant": ASSISTANT_YAML.replace("  provider: openai-codex\n  model: gpt-5.5\n", "")}, default_runtime="claude"))
    try:
        [unit] = app.units
        assert isinstance(unit.flow.profile, AcpProfile) and unit.spec.runtime == "claude"
        assert isinstance(app.runtime, RuntimeRouter) and isinstance(app.runtime.driver_for("assistant"), AcpRuntime)
    finally:
        _close(app)


async def test_a_deployments_provider_for_another_runtime_refuses_the_agent_with_the_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    app = build_app(_settings(tmp_path, default_provider="openai-codex", default_model="gpt-5.5"))
    try:
        assert [unit.spec.name for unit in app.units] == ["assistant"]
        assert "runtime.provider 'openai-codex': this runtime calls anthropic alone (leave it out, or name it)" in caplog.text
    finally:
        _close(app)


def test_an_agent_on_another_runtime_with_a_container_of_its_own_is_refused_at_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "coder-token")
    monkeypatch.setenv("AGENTS_HOST_TOKEN__CODER", "host-token")
    with pytest.raises(RuntimeError, match="agent coder runs on claude, which cannot run in a container of its own yet"):
        build_app(_settings(tmp_path, agent_hosts_enabled=True))


async def test_outside_the_engine_a_conversation_is_forgotten_the_way_its_runtime_forgets(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    kinds = {"assistant": "pi", "coder": "claude"}
    profiles = {
        "coder": AcpProfile(name="coder", config_dir=Path(settings.agents_path) / "agents" / "coder", adapter="claude", timeout=5.0),
    }
    forget = memory_forgetter(settings, kind_of=kinds.get, profile_of=profiles.get)
    memory = settings.resolved_session_dir / "assistant" / "assistant--c1" / "2026-01-01T00-00_assistant--c1.jsonl"
    memory.parent.mkdir(parents=True)
    memory.write_text("{}")
    await forget("assistant", "assistant--c1")
    assert not memory.exists()
    # The adapter's conversation: nothing noted for it, so nothing is asked of a
    # process — and nothing of pi's is touched either way.
    note = settings.resolved_session_dir / "coder" / "coder--c1"
    note.mkdir(parents=True)
    (note / "stray.jsonl").write_text("{}")
    await forget("coder", "coder--c1")
    assert (note / "stray.jsonl").exists()


def test_the_runtime_word_is_read_live_from_the_specs() -> None:
    specs = {"a": dataclasses.replace(_blank_spec(), runtime="claude")}
    kind_of = kind_lookup(specs.get)
    assert kind_of("a") == "claude" and kind_of("b") is None
    specs["a"] = dataclasses.replace(specs["a"], runtime="pi")
    assert kind_of("a") == "pi"


def _blank_spec():
    from crucible.ports.agent import AgentSpec

    return AgentSpec(name="a", display_name="A", role="r", description="", profile_dir=Path("agents/a"))
