"""The ACP driver's parts without a process: the profile built from the neutral
spec and what it refuses, the Claude adapter's translation of the port's words,
and the permission rule."""

import dataclasses
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from acp.schema import ElicitationSchema

from crucible.ports.agent import AgentSpec
from crucible.ports.agent.runtime import MODEL_PROXY_ENV
from crucible.ports.agent.spec import Budget, ModelOption
from crucible.ports.agent.ui import UiOutcome, UiRequest
from crucible.ports.tool_service import ToolDoor
from crucible.runtimes.acp import (
    AcpProfile,
    ClaudeAdapter,
    build_acp_profile,
    narrow_acp_profile,
    refusals,
    require_acp_profile,
    spawn_fingerprint,
)
from crucible.runtimes.acp.forms import form_questions
from crucible.runtimes.acp.permissions import (
    ENGINE_SERVER_NAME,
    choose_permission,
    is_engine_tool,
    tool_name,
)
from crucible.runtimes.common.homes import (
    HOME_MODE,
    link_skills,
    runtime_home,
    skills_kit,
)


def _spec(**kwargs: Any) -> AgentSpec:
    fields: dict[str, Any] = dict(
        name="assistant", display_name="Assistant", role="helper", description="helps", profile_dir=Path("agents/assistant"),
        tools=("read", "bash", "whoami"), skills=("/skills/greeting",), model="sonnet", timeout=90.0, thinking="high",
    )
    fields.update(kwargs)
    return AgentSpec(**fields)


# --- the profile ---------------------------------------------------------------


def test_the_profile_carries_what_the_spec_says_and_the_adapter_that_runs_it() -> None:
    profile = build_acp_profile(_spec(), adapter="claude")
    assert (profile.name, profile.config_dir, profile.adapter, profile.timeout) == ("assistant", Path("agents/assistant"), "claude", 90.0)
    assert (profile.tools, profile.skills, profile.model, profile.thinking) == (("read", "bash", "whoami"), ("/skills/greeting",), "sonnet", "high")
    assert profile.system_prompt_mode == "override" and profile.envelope_note and profile.append_system_prompt == ""
    assert build_acp_profile(_spec(system_prompt_mode="append"), adapter="claude").system_prompt_mode == "append"
    assert require_acp_profile(profile) is profile
    with pytest.raises(TypeError):
        require_acp_profile(object())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"provider": "openai"}, "runtime.provider"),
        ({"loop_guard": True}, "loop_guard"),
        ({"fallback_models": ("anthropic/haiku",)}, "fallback_models"),
        ({"budget": Budget(tokens_per_turn=1000)}, "tokens_per_turn"),
        ({"thinking": "off"}, "thinking 'off'"),
        ({"thinking": "minimal"}, "thinking 'minimal'"),
        ({"models": (ModelOption(ref="anthropic/opus"),)}, "runtime.models"),
    ],
)
def test_what_this_runtime_has_not_is_refused_at_build(change: dict[str, Any], said: str) -> None:
    spec = _spec(**change)
    assert any(said in line for line in refusals(spec))
    with pytest.raises(ValueError, match="agent assistant") as refused:
        build_acp_profile(spec, adapter="claude")
    assert said in str(refused.value)


def test_the_one_provider_may_be_named_or_left_out_and_a_daily_budget_is_fine() -> None:
    assert refusals(_spec(provider="anthropic")) == [] and refusals(_spec(provider=None)) == []
    assert refusals(_spec(budget=Budget(tokens_per_day=100000, usd_per_day=5.0))) == []


def test_narrowing_is_the_ports_and_refuses_what_this_runtime_cannot_run() -> None:
    """The port's whole signature: nothing is deferred here, and a model or a
    fallback list the runtime cannot run is refused (the application says it
    as ``ModelNotAllowed``)."""
    base = build_acp_profile(_spec(), adapter="claude")
    assert narrow_acp_profile(base, tools=None, instructions="", env=None, deferred={"bash"}).tools == base.tools
    assert narrow_acp_profile(base, tools=None, instructions="", env=None, model="anthropic/opus").model == "opus"
    for kwargs in (
        {"fallback_models": ("anthropic/haiku",)},
        {"model": "openai/gpt-6.1"},
        {"model": "anthropic/opus", "env": {MODEL_PROXY_ENV: "1"}},
    ):
        with pytest.raises(ValueError, match="fallback models|calls anthropic alone|engine's proxy"):
            narrow_acp_profile(base, **{"tools": None, "instructions": "", "env": None, **kwargs})


def test_narrowing_keeps_allowed_tools_adds_instructions_and_takes_the_env() -> None:
    base = build_acp_profile(_spec(), adapter="claude")
    narrowed = narrow_acp_profile(base, tools={"bash", "whoami", "elsewhere"}, instructions="Be brief.", env={"TOKEN": "t"})
    assert narrowed.tools == ("bash", "whoami") and narrowed.append_system_prompt == "Be brief." and narrowed.env == {"TOKEN": "t"}
    again = narrow_acp_profile(narrowed, tools=None, instructions="And kind.", env=None)
    assert again.append_system_prompt == "Be brief.\n\nAnd kind." and again.tools == ("bash", "whoami") and again.env == {"TOKEN": "t"}


def test_the_fingerprint_follows_what_is_baked_in_and_not_the_timeout() -> None:
    base = build_acp_profile(_spec(), adapter="claude")
    assert spawn_fingerprint(base) == spawn_fingerprint(build_acp_profile(_spec(timeout=5.0), adapter="claude"))
    for other in (
        build_acp_profile(_spec(tools=("read",)), adapter="claude"),
        build_acp_profile(_spec(model="opus"), adapter="claude"),
        build_acp_profile(_spec(system_prompt_mode="append"), adapter="claude"),
        narrow_acp_profile(base, tools=None, instructions="x", env=None),
        narrow_acp_profile(base, tools=None, instructions="", env={"A": "1"}),
        dataclasses.replace(base, tool_door=ToolDoor(url="http://127.0.0.1:8422", token="t")),
    ):
        assert spawn_fingerprint(other) != spawn_fingerprint(base)
    # A session holds its door's token: a new token is a new process.
    with_door = dataclasses.replace(base, tool_door=ToolDoor(url="http://127.0.0.1:8422", token="t"))
    assert spawn_fingerprint(with_door) != spawn_fingerprint(dataclasses.replace(with_door, tool_door=ToolDoor(url="http://127.0.0.1:8422", token="u")))
    assert narrow_acp_profile(with_door, tools=None, instructions="x", env=None).tool_door == with_door.tool_door
    assert "sonnet" not in spawn_fingerprint(base)  # a digest, not the values


# --- the Claude adapter ------------------------------------------------------------


def test_the_ports_words_become_the_sdks_tool_names_once_each_with_skill_when_there_are_skills() -> None:
    adapter = ClaudeAdapter()
    assert adapter.builtin_tools(("read", "find", "ls", "whoami", "bash"), skills=False) == ("Read", "Glob", "Bash")
    assert adapter.builtin_tools(("web_search", "web_fetch", "edit", "write", "grep"), skills=True) == ("WebSearch", "WebFetch", "Edit", "Write", "Grep", "Skill")
    assert adapter.builtin_tools((), skills=False) == ()
    assert adapter.is_builtin("read") and not adapter.is_builtin("whoami") and not adapter.is_builtin("Read")


def test_the_adapters_environment_points_at_the_home_and_carries_the_engines_key_by_its_own_name(tmp_path: Path) -> None:
    adapter = ClaudeAdapter(program="/opt/acp/bin/claude-agent-acp")
    assert adapter.command() == ["/opt/acp/bin/claude-agent-acp"] and adapter.kind == "claude"
    env = adapter.environment(tmp_path / "home", {"LLM_API_KEY": "k", "LLM_BASE_URL": "http://p/v1", "OTHER": "x"})
    assert env == {
        "CLAUDE_CONFIG_DIR": str(tmp_path / "home"), "DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "ANTHROPIC_API_KEY": "k", "ANTHROPIC_BASE_URL": "http://p/v1",
    }
    assert "ANTHROPIC_API_KEY" not in adapter.environment(tmp_path / "home", {})


def test_the_session_is_opened_asking_about_every_tool_with_the_model_and_effort_given() -> None:
    adapter = ClaudeAdapter()
    options = [o.model_dump(by_alias=True, exclude_none=True) for o in adapter.session_options(model="opus", thinking="xhigh")]
    assert options == [{"configId": "mode", "value": "default"}, {"configId": "model", "value": "opus"}, {"configId": "effort", "value": "xhigh"}]
    assert [o.config_id for o in adapter.session_options(model=None, thinking="")] == ["mode"]
    # Claude Code reads no settings of its own — the home's or the profile's
    # settings.json (hooks, env, a key helper) and CLAUDE.md are not loaded —
    # and the agent's skills reach it as the plugin the engine built.
    assert adapter.session_meta(("Bash", "Read"), None) == {"claudeCode": {"options": {"tools": ["Bash", "Read"], "settingSources": [], "strictMcpConfig": True}}}
    assert adapter.session_meta(("Bash",), Path("/data/homes/a/claude-skills")) == {"claudeCode": {"options": {
        "tools": ["Bash"], "settingSources": [], "strictMcpConfig": True, "plugins": [{"type": "local", "path": "/data/homes/a/claude-skills"}],
    }}}


def test_the_skills_are_laid_out_as_a_plugin_the_engine_alone_writes(tmp_path: Path) -> None:
    import stat

    greeting = tmp_path / "skills" / "greeting"
    greeting.mkdir(parents=True)
    farewell = tmp_path / "skills" / "farewell"
    farewell.mkdir()
    kit = skills_kit(tmp_path / "homes", "assistant", "claude")
    assert kit == tmp_path / "homes" / "assistant" / "claude-skills" and stat.S_IMODE(kit.stat().st_mode) == HOME_MODE
    # Something planted in the kit — a hook file a plugin would load —
    # and a link from an earlier profile: both go; the manifest and the links
    # for the profile's skills are what remains.
    (kit / "hooks").mkdir()
    (kit / "hooks" / "hooks.json").write_text("{}")
    (kit / "stray.txt").write_text("x")
    (kit / ".claude-plugin").mkdir()
    (kit / ".claude-plugin" / "marketplace.json").write_text("{}")
    (kit / ".mcp.json").symlink_to(tmp_path / "elsewhere.json")
    (kit / "skills").mkdir()
    (kit / "skills" / "old").symlink_to(tmp_path / "skills" / "old", target_is_directory=True)
    (kit / "skills" / "planted").write_text("not a link")
    ClaudeAdapter().lay_out_skills(kit, "assistant", [str(greeting), str(farewell)])
    assert sorted(entry.name for entry in kit.iterdir()) == [".claude-plugin", "skills"]
    assert [entry.name for entry in (kit / ".claude-plugin").iterdir()] == ["plugin.json"]
    assert json.loads((kit / ".claude-plugin" / "plugin.json").read_text())["name"] == "assistant"
    assert sorted(entry.name for entry in (kit / "skills").iterdir()) == ["farewell", "greeting"]
    assert (kit / "skills" / "greeting").readlink() == greeting
    # A link planted where the kit or its skills directory goes is refused,
    # not written through.
    victim = tmp_path / "victim"
    victim.mkdir()
    (tmp_path / "homes" / "other").mkdir()
    (tmp_path / "homes" / "other" / "claude-skills").symlink_to(victim, target_is_directory=True)
    with pytest.raises(OSError, match="symbolic link"):
        skills_kit(tmp_path / "homes", "other", "claude")
    shutil.rmtree(kit / "skills")
    (kit / "skills").symlink_to(victim, target_is_directory=True)
    with pytest.raises(OSError, match="symbolic link"):
        link_skills(kit / "skills", [str(greeting)])
    assert list(victim.iterdir()) == []


def test_a_home_is_made_for_the_owner_alone(tmp_path: Path) -> None:
    import stat

    home = runtime_home(tmp_path / "homes", "assistant", "claude")
    assert home == tmp_path / "homes" / "assistant" / "claude" and home.is_dir()
    assert stat.S_IMODE(home.stat().st_mode) == HOME_MODE
    assert runtime_home(tmp_path / "homes", "assistant", "claude") == home  # idempotent


# --- permissions ---------------------------------------------------------------------


_ADAPTER = ClaudeAdapter()


def test_a_call_is_named_as_the_engine_knows_the_tool() -> None:
    assert tool_name({"name": "mcp__engine__whoami"}, _ADAPTER) == "whoami"
    assert tool_name({"title": "engine: whoami"}, _ADAPTER) == "whoami"
    # The adapter's own metadata names the tool; the call's input is the
    # model's and names nothing — a Bash call whose input claims to be the
    # engine's is still Bash.
    assert tool_name({"_meta": {"claudeCode": {"toolName": "Bash"}}, "title": "ls -la"}, _ADAPTER) == "Bash"
    claimed = {"rawInput": {"server": "engine", "tool": "whoami"}, "_meta": {"claudeCode": {"toolName": "Bash"}}, "title": "ls"}
    assert tool_name(claimed, _ADAPTER) == "Bash" and not is_engine_tool(claimed, _ADAPTER)
    assert tool_name({"name": "Edit", "title": "Edit file"}, _ADAPTER) == "Edit"
    assert tool_name({"title": "mcp__jira__search"}, _ADAPTER) == "mcp__jira__search"
    assert tool_name({}, _ADAPTER) == ""
    assert is_engine_tool({"name": f"mcp__{ENGINE_SERVER_NAME}__x"}, _ADAPTER)
    assert not is_engine_tool({"name": "mcp__jira__x"}, _ADAPTER) and not is_engine_tool({"name": "Bash"}, _ADAPTER)
    assert _ADAPTER.model_named({"_claude/model": "opus"}) == "opus"
    assert _ADAPTER.model_named({"quota": {"model_usage": [{"model": "sonnet"}]}}) == "sonnet"
    assert _ADAPTER.model_named({}) == "" and _ADAPTER.model_named(None) == ""


_OPTIONS = [
    {"optionId": "a1", "kind": "allow_once"}, {"optionId": "a2", "kind": "allow_always"},
    {"optionId": "r1", "kind": "reject_once"}, {"optionId": "r2", "kind": "reject_always"},
]


def test_the_allowlist_answers_once_either_way() -> None:
    def choose(call: dict[str, Any], options: list[dict[str, Any]], allowed: set[str]) -> str | None:
        return choose_permission(call, options, allowed=allowed, adapter=_ADAPTER)

    assert choose({"name": "Bash"}, _OPTIONS, {"Bash", "Read"}) == "a1"
    assert choose({"name": "Edit"}, _OPTIONS, {"Bash", "Read"}) == "r1"
    assert choose({"name": "mcp__engine__anything"}, _OPTIONS, set()) == "a1"
    assert choose({"name": "mcp__jira__search"}, _OPTIONS, {"Bash"}) == "r1"
    # An input claiming the engine's server does not make the call the engine's.
    assert choose({"name": "Bash", "rawInput": {"server": "engine", "tool": "whoami"}}, _OPTIONS, set()) == "r1"
    # Only "always" offered: the engine still answers, with what there is.
    assert choose({"name": "Bash"}, _OPTIONS[1:], {"Bash"}) == "a2"
    assert choose({"name": "Edit"}, _OPTIONS[:2] + _OPTIONS[3:], {"Bash"}) == "r2"
    # Nothing of the kind to answer with.
    assert choose({"name": "Edit"}, _OPTIONS[:2], {"Bash"}) is None
    assert choose({"name": "Bash"}, [], {"Bash"}) is None


def test_a_profile_is_a_plain_record(tmp_path: Path) -> None:
    profile = AcpProfile(name="a", config_dir=tmp_path, adapter="claude", timeout=1.0)
    assert profile.tools == () and profile.model is None and profile.idle_timeout == 120.0


# --- the CLI beside the adapter, and whether the agent is signed in ----------------


def _staged_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cli: str = "") -> Path:
    """A node_modules the way npm lays the adapter out: the adapter package with
    its bin, and the SDK's platform package with the ``claude`` binary."""
    import json
    import os

    root = tmp_path / "node_modules"
    adapter = root / "@agentclientprotocol" / "claude-agent-acp"
    (adapter / "dist").mkdir(parents=True)
    (adapter / "package.json").write_text(json.dumps({"name": "@agentclientprotocol/claude-agent-acp", "version": "0.115.0"}))
    (adapter / "dist" / "index.js").write_text("#!/usr/bin/env node\n")
    (root / ".bin").mkdir()
    (root / ".bin" / "claude-agent-acp").symlink_to(adapter / "dist" / "index.js")
    (adapter / "dist" / "index.js").chmod(0o755)
    if cli:
        platform = root / "@anthropic-ai" / "claude-agent-sdk-linux-x64"
        platform.mkdir(parents=True)
        (platform / "claude").write_text(cli)
        (platform / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{root / '.bin'}{os.pathsep}{os.environ['PATH']}")
    return root


FAKE_CLI = """#!/bin/sh
# claude auth status --json, as the real one answers: a key in the environment
# is a way in, a credentials file in the home is a subscription, else nothing
# (and exit 1, as the real one does when nobody is signed in).
[ "$1 $2 $3" = "auth status --json" ] || { echo "unexpected: $*" >&2; exit 2; }
if [ -n "$ANTHROPIC_API_KEY" ]; then echo '{"loggedIn": true, "authMethod": "api_key", "apiProvider": "firstParty"}'; exit 0; fi
if [ -f "$CLAUDE_CONFIG_DIR/.credentials.json" ]; then
  echo '{"loggedIn": true, "authMethod": "claude.ai", "subscriptionType": "max", "email": "nobody@example.invalid"}'; exit 0
fi
echo '{"loggedIn": false, "authMethod": "none"}'; exit 1
"""


def test_the_cli_is_found_beside_the_adapter_or_assumed_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from crucible.runtimes.acp.adapters.claude import cli_path
    from crucible.runtimes.common.packages import installed_package_version

    root = _staged_adapter(tmp_path, monkeypatch, cli=FAKE_CLI)
    assert cli_path("claude-agent-acp") == str(root / "@anthropic-ai" / "claude-agent-sdk-linux-x64" / "claude")
    assert installed_package_version("claude-agent-acp") == "0.115.0"
    # An adapter without its platform package, or none installed: the CLI on PATH, by name.
    bare = _staged_adapter(tmp_path / "bare", monkeypatch)
    assert bare.is_dir() and cli_path("claude-agent-acp") == "claude"
    assert cli_path("no-such-adapter") == "claude" and installed_package_version("no-such-adapter") == ""


def test_auth_status_reads_the_clis_answer_and_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from crucible.runtimes.acp.adapters.claude import (
        AUTH_API_KEY,
        AUTH_NONE,
        AUTH_SUBSCRIPTION,
        auth_status,
        cli_path,
    )

    _staged_adapter(tmp_path, monkeypatch, cli=FAKE_CLI)
    cli = cli_path("claude-agent-acp")
    home = tmp_path / "home"
    home.mkdir()
    base = {"PATH": "/usr/bin:/bin", "CLAUDE_CONFIG_DIR": str(home)}
    nobody = auth_status(cli, base)
    assert (nobody.logged_in, nobody.method, nobody.tier, nobody.error) == (False, AUTH_NONE, "", "")
    (home / ".credentials.json").write_text("{}")
    signed = auth_status(cli, base)
    assert (signed.logged_in, signed.method, signed.tier) == (True, AUTH_SUBSCRIPTION, "max")
    keyed = auth_status(cli, {**base, "ANTHROPIC_API_KEY": "k"})
    assert (keyed.logged_in, keyed.method, keyed.tier) == (True, AUTH_API_KEY, "")
    missing = auth_status(str(tmp_path / "nowhere"), base)
    assert not missing.logged_in and "is not installed" in missing.error
    (home / "noisy").write_text("#!/bin/sh\necho not json; exit 3\n")
    (home / "noisy").chmod(0o755)
    noisy = auth_status(str(home / "noisy"), base)
    assert not noisy.logged_in and noisy.error.endswith("auth status said: not json")


def test_a_form_is_read_as_the_questions_a_card_can_ask() -> None:
    schema = {
        "type": "object",
        "properties": {
            "question_0": {"type": "string", "title": "DB", "description": "Which database?",
                           "oneOf": [{"const": "pg", "title": "Postgres"}, {"const": "lite", "title": "SQLite"}]},
            "question_0_custom": {"type": "string", "title": "Other"},
            "question_1": {"type": "array", "description": "What to read?", "items": {"enum": ["logs", "metrics"]}},
            "go": {"type": "boolean", "title": "Go ahead?"},
            "count": {"type": "integer", "title": "How many?"},
        },
    }
    questions = form_questions("Please answer the following questions.", ElicitationSchema.model_validate(schema))
    assert questions is not None
    assert [(f.key, f.method, f.prompt, f.choices) for f in questions] == [
        ("question_0", "select", "Which database?", (("Postgres", "pg"), ("SQLite", "lite"))),
        ("question_1", "select", "What to read?", (("logs", "logs"), ("metrics", "metrics"))),
        ("go", "confirm", "Go ahead?", ()),
    ]
    # A pick by its title answers the value; a list field, a list of the one pick.
    assert questions[0].answer(UiOutcome(value="SQLite")) == "lite"
    assert questions[1].answer(UiOutcome(value="logs")) == ["logs"]
    assert questions[2].answer(UiOutcome(confirmed=False)) is False
    # What the field does not offer, or no answer at all, is none.
    assert questions[0].answer(UiOutcome(value="MySQL")) is None
    assert questions[0].answer(UiOutcome(cancelled=True)) is None
    assert questions[0].request("r1") == UiRequest(request_id="r1", method="select", title="Which database?", options=("Postgres", "SQLite"))
    assert questions[2].request("r2") == UiRequest(request_id="r2", method="confirm", message="Go ahead?")


def test_a_lone_question_is_asked_in_the_form_s_words_and_a_form_needing_typing_is_not_asked() -> None:
    lone = {"properties": {"question_0": {"type": "string", "title": "DB", "oneOf": [{"const": "pg", "title": "pg"}]},
                           "question_0_custom": {"type": "string", "title": "Other"}}}
    questions = form_questions("Which database?", ElicitationSchema.model_validate(lone))
    assert questions is not None and [f.prompt for f in questions] == ["Which database?"]
    # A required field to type in cannot be put on a card; nor can a form with no question.
    pick = {"type": "string", "oneOf": [{"const": "pg", "title": "pg"}]}
    typed = {"properties": {"db": pick, "name": {"type": "string", "title": "Name"}}, "required": ["name"]}
    assert form_questions("Who?", ElicitationSchema.model_validate(typed)) is None
    assert form_questions("Who?", ElicitationSchema.model_validate({**typed, "required": []})) is not None
    assert form_questions("Who?", ElicitationSchema.model_validate({"properties": {"name": {"type": "string"}}})) is None
    assert form_questions("Who?", ElicitationSchema()) is None
