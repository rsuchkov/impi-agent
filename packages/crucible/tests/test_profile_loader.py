# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from pathlib import Path

import pytest

from crucible.ports.agent.spec import AgentSpec
from crucible.profiles import FsProfileStore, ProfileError
from crucible.runtimes.pi import build_pi_profile

GOOD_YAML = """\
name: assistant
display_name: R42 Assistant
role: personal-assistant
description: Personal assistant.
runtime:
  provider: openai-codex
  model: gpt-5.5
  timeout: 120
  tools: [list_agents]
"""


def _write_agent(root: Path, name: str, content: str) -> None:
    agent_dir = root / "agents" / name
    agent_dir.mkdir(parents=True)
    (agent_dir / "agent.yaml").write_text(content, encoding="utf-8")
    (agent_dir / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")


def test_loads_valid_profile(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    store = FsProfileStore(tmp_path, library=None)

    spec = store.get("assistant")
    assert spec.display_name == "R42 Assistant"
    assert spec.role == "personal-assistant"
    assert spec.provider == "openai-codex"
    assert spec.model == "gpt-5.5"
    assert spec.timeout == 120.0
    assert spec.tools == ("list_agents",)
    assert spec.profile_dir == tmp_path / "agents" / "assistant"
    assert [s.name for s in store.list()] == ["assistant"]


def test_a_relative_agents_directory_gives_absolute_profile_paths(tmp_path: Path, monkeypatch) -> None:
    """``AGENTS_PATH=.``: a runtime runs in the profile's directory, so a path
    relative to where the engine started would point nowhere from there."""
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    monkeypatch.chdir(tmp_path)
    spec = FsProfileStore(".", library=None).get("assistant")
    assert spec.profile_dir.is_absolute() and spec.profile_dir == tmp_path / "agents" / "assistant"


def test_build_pi_profile_maps_neutral_spec(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    store = FsProfileStore(tmp_path, library=None)

    # The pi runtime maps the neutral spec onto its own profile (not the loader).
    profile = build_pi_profile(store.get("assistant"))
    assert profile.name == "assistant"
    assert profile.config_dir == tmp_path / "agents" / "assistant"
    assert profile.timeout == 120.0
    assert profile.tools == ("list_agents",)
    assert profile.provider == "openai-codex"
    assert profile.model == "gpt-5.5"
    assert profile.skills == ()


def test_parses_and_resolves_skills(tmp_path: Path) -> None:
    yaml_with_skills = GOOD_YAML.replace(
        "tools: [list_agents]",
        "tools: [read, bash]\n  skills: [skills/hello, /abs/skills/greet]",
    )
    _write_agent(tmp_path, "assistant", yaml_with_skills)
    store = FsProfileStore(tmp_path, library=None)

    spec = store.get("assistant")
    profile_dir = tmp_path / "agents" / "assistant"
    # relative resolved against the profile dir; absolute passes through.
    assert spec.skills == (str((profile_dir / "skills/hello").resolve()), "/abs/skills/greet")
    assert build_pi_profile(spec).skills == spec.skills


def _yaml_with_skills(value: str) -> str:
    return GOOD_YAML.replace("tools: [list_agents]", f"tools: [read, bash]\n  skills: {value}")


def test_a_bare_skill_name_is_the_agents_own_skill_and_one_kept_the_old_way_is_sent_home(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_skills("[agent-builder]"))
    profile_dir = tmp_path / "agents" / "assistant"
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    # Resolved by the neutral store to the profile's own skills/<name>, whether or
    # not it is there yet; the driver adds nothing.
    own = str((profile_dir / "skills" / "agent-builder").resolve())
    assert spec.skills == (own,) and build_pi_profile(spec).skills == (own,)
    # Kept where a profile kept its skills before: refused, with where to move it.
    (profile_dir / ".pi" / "skills" / "agent-builder").mkdir(parents=True)
    with pytest.raises(ProfileError, match=r"is at .*\.pi/skills/agent-builder; .* move it there"):
        FsProfileStore(tmp_path, library=None).get("assistant")
    (profile_dir / "skills" / "agent-builder").mkdir(parents=True)  # moved (a copy left behind is ignored)
    assert FsProfileStore(tmp_path, library=None).get("assistant").skills == (own,)


def test_a_profile_without_its_personality_is_refused_and_one_kept_the_old_way_is_sent_home(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    profile_dir = tmp_path / "agents" / "assistant"
    (profile_dir / "SYSTEM.md").unlink()
    with pytest.raises(ProfileError, match="no SYSTEM.md beside it"):
        FsProfileStore(tmp_path, library=None)
    (profile_dir / ".pi").mkdir()
    (profile_dir / ".pi" / "SYSTEM.md").write_text("You are kept the old way.\n", encoding="utf-8")
    with pytest.raises(ProfileError, match=r"SYSTEM.md is at .*\.pi/SYSTEM.md; .* move it to .*assistant/SYSTEM.md"):
        FsProfileStore(tmp_path, library=None)


def test_skills_override_replaces_agent_yaml_list(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_skills("[agent-builder, skill-authoring]"))
    store = FsProfileStore(tmp_path, skills_override=lambda name: ("agent-builder",), library=None)
    assert store.get("assistant").skills == (str(tmp_path / "agents" / "assistant" / "skills" / "agent-builder"),)


def test_skills_override_empty_disables_all(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_skills("[agent-builder]"))
    store = FsProfileStore(tmp_path, skills_override=lambda name: (), library=None)  # set-but-empty
    assert store.get("assistant").skills == ()


def test_skills_override_none_keeps_agent_yaml(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_skills("[agent-builder]"))
    store = FsProfileStore(tmp_path, skills_override=lambda name: None, library=None)  # unset
    assert store.get("assistant").skills == (str(tmp_path / "agents" / "assistant" / "skills" / "agent-builder"),)


def test_bad_skills_type_raises(tmp_path: Path) -> None:
    _write_agent(
        tmp_path, "assistant",
        GOOD_YAML.replace("tools: [list_agents]", "tools: []\n  skills: notalist"),
    )
    with pytest.raises(ProfileError, match="runtime.skills"):
        FsProfileStore(tmp_path, library=None)


def test_minimal_profile_gets_defaults(tmp_path: Path) -> None:
    _write_agent(
        tmp_path,
        "minimal",
        "name: minimal\nrole: helper\n",
    )
    store = FsProfileStore(tmp_path, default_timeout=99.0, library=None)

    spec = store.get("minimal")
    assert spec.display_name == "minimal"
    assert spec.provider is None  # no store default -> None (pi decides)
    assert spec.model is None
    assert spec.timeout == 99.0
    assert spec.tools == ()


def test_store_defaults_fill_omitted_provider_model(tmp_path: Path) -> None:
    _write_agent(tmp_path, "minimal", "name: minimal\nrole: helper\n")
    store = FsProfileStore(tmp_path, default_provider="openai-codex", default_model="gpt-5.5", library=None)

    spec = store.get("minimal")
    assert spec.provider == "openai-codex"  # filled from the store default
    assert spec.model == "gpt-5.5"


def test_agent_yaml_overrides_store_defaults(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)  # declares provider/model
    store = FsProfileStore(tmp_path, default_provider="other", default_model="other-model", library=None)

    spec = store.get("assistant")
    assert spec.provider == "openai-codex"  # agent.yaml wins over the default
    assert spec.model == "gpt-5.5"


def test_unknown_agent_raises_with_available_names(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    store = FsProfileStore(tmp_path, library=None)

    with pytest.raises(ProfileError, match="assistant"):
        store.get("developer")


def test_name_must_match_directory(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML.replace("name: assistant", "name: other"))
    with pytest.raises(ProfileError, match="must match its directory"):
        FsProfileStore(tmp_path, library=None)



def test_invalid_yaml_raises_with_path(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", "name: [unclosed")
    with pytest.raises(ProfileError, match="agent.yaml"):
        FsProfileStore(tmp_path, library=None)


def test_empty_repo_raises(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    with pytest.raises(ProfileError, match="No agent.yaml"):
        FsProfileStore(tmp_path, library=None)


def test_missing_agents_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="agents/"):
        FsProfileStore(tmp_path, library=None)


def _yaml_with_env(value: str) -> str:
    return GOOD_YAML.replace("tools: [list_agents]", f"tools: [read, bash]\n  env: {value}")


def test_runtime_env_absent_means_nothing_beyond_the_base_set(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    assert FsProfileStore(tmp_path, library=None).get("assistant").inherit == ()


def test_runtime_env_refuses_what_is_not_a_variable_name(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_env("['$(id)', OK]"))
    with pytest.raises(ProfileError, match="runtime.env"):
        FsProfileStore(tmp_path, library=None).get("assistant")


def test_inherit_override_replaces_the_agent_yaml_list(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_env("[BROWSER_CDP_URL]"))
    store = FsProfileStore(tmp_path, inherit_override=lambda name: ("OTHER",), library=None)
    assert store.get("assistant").inherit == ("OTHER",)
    store = FsProfileStore(tmp_path, inherit_override=lambda name: (), library=None)
    assert store.get("assistant").inherit == ()


@pytest.mark.parametrize("pattern", ["A*", "MY*", "AGENTS_MM*", "SLACK*", "TOOL_*", "*", "a b"])
def test_runtime_env_refuses_a_pattern_too_broad_or_over_the_engines_own(tmp_path: Path, pattern: str) -> None:
    """`A*` would take every AGENTS_* token; the engine's families are named one
    by one or not at all."""
    _write_agent(tmp_path, "assistant", _yaml_with_env(f"['{pattern}']"))
    with pytest.raises(ProfileError, match="runtime.env"):
        FsProfileStore(tmp_path, library=None).get("assistant")


def test_runtime_env_takes_a_name_or_a_family_with_a_real_prefix(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_env("[MYSERVICE_*, SLACK_BOT_TOKEN]"))
    assert FsProfileStore(tmp_path, library=None).get("assistant").inherit == (
        "MYSERVICE_*", "SLACK_BOT_TOKEN",
    )


def _yaml_with_runtime(extra: str) -> str:
    return GOOD_YAML.replace("tools: [list_agents]", f"tools: [read, bash]\n{extra}")


def test_runtime_confinement_and_its_paths_are_read_relative_to_the_profile(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime(
        "  confinement: agent\n  confinement_read: [/srv/checkout]\n  confinement_write: [state]\n"
    ))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert spec.confinement == "agent"
    assert spec.confinement_readable == (Path("/srv/checkout"),)
    assert spec.confinement_writable == ((tmp_path / "agents" / "assistant" / "state").resolve(),)


def test_runtime_confinement_refuses_what_is_not_a_level(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime("  confinement: none\n"))
    with pytest.raises(ProfileError, match="runtime.confinement"):
        FsProfileStore(tmp_path, library=None).get("assistant")


def test_the_operators_override_wins_over_the_profile(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime("  confinement: agent\n"))
    store = FsProfileStore(tmp_path, confinement_override=lambda name: "off", library=None)
    assert store.get("assistant").confinement == "off"


def test_a_bad_override_is_reported_under_its_own_key(tmp_path: Path, monkeypatch) -> None:
    """An invalid AGENTS_CONFINEMENT__ / AGENTS_ENV__ value sends the operator to
    the setting, not to a correct agent.yaml."""
    from crucible.config import Settings

    _write_agent(tmp_path, "assistant", _yaml_with_runtime("  confinement: agent\n  env: [MY_VAR]\n"))
    settings = Settings(dotenv_path="no-such.env")
    monkeypatch.setenv("AGENTS_CONFINEMENT__ASSISTANT", "none")
    with pytest.raises(ProfileError, match="^AGENTS_CONFINEMENT__ASSISTANT"):
        FsProfileStore(tmp_path, confinement_override=settings.confinement_for, library=None)
    monkeypatch.delenv("AGENTS_CONFINEMENT__ASSISTANT")
    monkeypatch.setenv("AGENTS_ENV__ASSISTANT", "AGENTS_*")
    with pytest.raises(ProfileError, match="^AGENTS_ENV__ASSISTANT"):
        FsProfileStore(tmp_path, inherit_override=settings.inherited_env_for, library=None)


def test_fallback_models_are_read_as_written(tmp_path: Path) -> None:
    # What the runtime makes of the list (its own model, repeats) is the
    # runtime's: the store keeps what the operator wrote, checked.
    _write_agent(tmp_path, "assistant", _yaml_with_runtime(
        "  fallback_models: [openrouter/anthropic/claude-x, openai-codex/gpt-5.5]\n"
    ))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert spec.fallback_models == ("openrouter/anthropic/claude-x", "openai-codex/gpt-5.5")


def test_fallback_models_default_and_override(tmp_path: Path) -> None:
    _write_agent(tmp_path, "plain", GOOD_YAML.replace("name: assistant", "name: plain"))
    _write_agent(tmp_path, "own", _yaml_with_runtime("  fallback_models: [local/small]\n").replace(
        "name: assistant", "name: own"
    ))
    store = FsProfileStore(tmp_path, default_fallback_models=("other/big",), library=None)
    assert store.get("plain").fallback_models == ("other/big",)
    assert store.get("own").fallback_models == ("local/small",)  # agent.yaml replaces the default
    overridden = FsProfileStore(
        tmp_path, default_fallback_models=("other/big",),
        fallback_models_override=lambda name: () if name == "own" else None, library=None,
    )
    assert overridden.get("own").fallback_models == ()  # an empty override turns it off
    assert overridden.get("plain").fallback_models == ("other/big",)


@pytest.mark.parametrize("value", ["[gpt-5.5]", "[\"openai-codex/ gpt\"]", "openai-codex/gpt-5.5", "[1]"])
def test_fallback_models_that_are_not_references_are_refused(tmp_path: Path, value: str) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime(f"  fallback_models: {value}\n"))
    with pytest.raises(ProfileError, match="runtime.fallback_models"):
        FsProfileStore(tmp_path, library=None)


def test_a_bad_fallback_override_is_reported_under_its_own_key(tmp_path: Path, monkeypatch) -> None:
    from crucible.config import Settings

    _write_agent(tmp_path, "assistant", GOOD_YAML)
    monkeypatch.setenv("AGENTS_FALLBACK_MODELS__ASSISTANT", "gpt-5.5")
    settings = Settings(dotenv_path="no-such.env")
    with pytest.raises(ProfileError, match="^AGENTS_FALLBACK_MODELS__ASSISTANT"):
        FsProfileStore(tmp_path, fallback_models_override=settings.fallback_models_for, library=None)


@pytest.mark.parametrize(("runtime", "default_model", "fails"), [
    ("provider: openai-codex", "", True),
    ("provider: openai-codex", "gpt-5.5", False),  # the deployment's default model completes it
    ("model: gpt-5.5", "", False),  # a model alone: the runtime finds its provider
    ("", "", False),  # neither: the runtime's own default
])
def test_a_provider_needs_a_model(tmp_path: Path, runtime: str, default_model: str, fails: bool) -> None:
    _write_agent(tmp_path, "assistant", f"name: assistant\nrole: r\nruntime:\n  tools: []\n  {runtime}\n")
    if fails:
        with pytest.raises(ProfileError, match="runtime.provider is set \\('openai-codex'\\) but runtime.model is not"):
            FsProfileStore(tmp_path, default_model=default_model, library=None).get("assistant")
    else:
        FsProfileStore(tmp_path, default_model=default_model, library=None).get("assistant")


def test_a_default_provider_alone_is_caught_where_it_is_used(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", "name: assistant\nrole: r\nruntime:\n  tools: []\n")
    with pytest.raises(ProfileError, match="but runtime.model is not"):
        FsProfileStore(tmp_path, default_provider="openai-codex", library=None).get("assistant")  # noqa: B018


def test_a_blank_default_provider_is_no_provider(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", "name: assistant\nrole: r\nruntime:\n  tools: []\n")
    spec = FsProfileStore(tmp_path, default_provider=" ", default_model=" ", library=None).get("assistant")
    assert spec.provider is None and spec.model is None


@pytest.mark.parametrize("entry", ["*", "read*", "mcp__*", "+codemode", "-write", " -write"])
def test_a_tool_entry_names_one_tool(tmp_path: Path, entry: str) -> None:
    """The list is the whole allowlist: a pattern, or an edit of the runtime's
    default selection, would give the agent tools nobody named."""
    _write_agent(tmp_path, "assistant", f"name: assistant\nrole: r\nruntime:\n  tools: [read, {entry!r}]\n")
    with pytest.raises(ProfileError, match="name each tool"):
        FsProfileStore(tmp_path, library=None).get("assistant")


def test_a_tool_name_with_a_dash_inside_is_a_name(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", "name: assistant\nrole: r\nruntime:\n  tools: [ask-user, read]\n")
    assert FsProfileStore(tmp_path, library=None).get("assistant").tools == ("ask-user", "read")


def test_runtime_thinking_is_a_level_and_nothing_else(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime("  thinking: High\n"))
    assert FsProfileStore(tmp_path, library=None).get("assistant").thinking == "high"
    _write_agent(tmp_path, "plain", GOOD_YAML.replace("name: assistant", "name: plain"))
    assert FsProfileStore(tmp_path, library=None).get("plain").thinking == ""  # the runtime's default
    bad = tmp_path / "bad"
    _write_agent(bad, "assistant", _yaml_with_runtime("  thinking: loud\n"))
    with pytest.raises(ProfileError, match="runtime.thinking: thinking level 'loud' is not one of off, minimal"):
        FsProfileStore(bad, library=None)


def test_runtime_idle_timeout_and_wrap_up_after_are_read_and_checked(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime("  timeout: 300\n  idle_timeout: 45\n  wrap_up_after: 240\n"))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert (spec.timeout, spec.idle_timeout, spec.wrap_up_after) == (300.0, 45.0, 240.0)
    _write_agent(tmp_path, "plain", GOOD_YAML.replace("name: assistant", "name: plain"))
    plain = FsProfileStore(tmp_path, library=None).get("plain")
    assert (plain.idle_timeout, plain.wrap_up_after) == (120.0, 0.0)  # the watchdog on, the wrap-up off
    late = tmp_path / "late"
    _write_agent(late, "assistant", _yaml_with_runtime("  timeout: 100\n  wrap_up_after: 100\n"))
    with pytest.raises(ProfileError, match="runtime.wrap_up_after \\(100\\) must come before runtime.timeout \\(100\\)"):
        FsProfileStore(late, library=None)
    bad = tmp_path / "bad"
    _write_agent(bad, "assistant", _yaml_with_runtime("  idle_timeout: -1\n"))
    with pytest.raises(ProfileError, match="runtime.idle_timeout must be a number of seconds, 0 for never"):
        FsProfileStore(bad, library=None)


def test_tools_in_shared_narrows_what_a_room_may_use_in_the_same_forms(tmp_path: Path) -> None:
    def spec_of(block: str, name: str = "assistant"):
        root = tmp_path / name  # a directory each: the store reads every manifest in one
        _write_agent(root, name, f"name: {name}\nrole: r\nruntime:\n" + block)
        return FsProfileStore(root, library=None).get(name)

    assert spec_of("  tools: [read, bash, write]\n  tools_in_channels: [read]\n", "a1").tools_in_channels == ("read",)
    assert spec_of("  tools: [read, bash, write]\n  tools_in_channels: {except: [bash, write]}\n", "a2").tools_in_channels == ("read",)
    assert spec_of("  tools: [read]\n", "a3").tools_in_channels is None  # not named: no narrowing
    assert spec_of("  tools: [read]\n  tools_in_channels: []\n", "a4").tools_in_channels == ()  # named empty: no tool in a room
    for n, (block, said) in enumerate([
        ("  tools: [read]\n  tools_in_channels: [bash]\n", "runtime.tools_in_channels names 'bash', which runtime.tools does not"),
        ("  tools: [read]\n  tools_in_channels: {except: [bash]}\n", "runtime.tools_in_channels.except names 'bash'"),
        ("  tools: [read]\n  tools_in_channels: read\n", "runtime.tools_in_channels must be a list of tool names"),
    ]):
        with pytest.raises(ProfileError, match=said):
            spec_of(block, name=f"bad{n}")


def test_runtime_confirm_names_tools_the_agent_has_once_each(tmp_path: Path) -> None:
    def spec_of(block: str, name: str = "assistant"):
        root = tmp_path / name
        _write_agent(root, name, f"name: {name}\nrole: r\nruntime:\n" + block)
        return FsProfileStore(root, library=None).get(name)

    assert spec_of("  tools: [read, bash, edit]\n  confirm: [bash, edit, bash]\n", "a1").builtins_to_confirm == ("bash", "edit")
    assert spec_of("  tools: [read]\n", "a2").builtins_to_confirm == ()  # not named: nothing is asked about
    for n, (block, said) in enumerate([
        ("  tools: [read]\n  confirm: [bash]\n", "runtime.confirm names 'bash', which runtime.tools does not"),
        ("  tools: [read]\n  confirm: bash\n", "runtime.confirm must be a list of tool names"),
        ("  tools: [read]\n  confirm: [1]\n", "runtime.confirm must be a list of tool names"),
        ("  tools: [read]\n  confirm: [' ']\n", "runtime.confirm has an empty tool name"),
    ]):
        with pytest.raises(ProfileError, match=said):
            spec_of(block, name=f"bad{n}")


def test_runtime_session_control_is_off_unless_said_and_a_yes_or_no(tmp_path: Path) -> None:
    def spec_of(block: str, name: str):
        root = tmp_path / name
        _write_agent(root, name, f"name: {name}\nrole: r\nruntime:\n" + block)
        return FsProfileStore(root, library=None).get(name)

    assert spec_of("  tools: [read]\n", "a1").session_control is False
    assert spec_of("  session_control: true\n", "a2").session_control is True
    for n, value in enumerate(("yes-please", "1", "[true]")):
        with pytest.raises(ProfileError, match="runtime.session_control must be true or false"):
            spec_of(f"  session_control: {value}\n", f"bad{n}")


def test_runtime_project_instructions_is_off_unless_said_and_a_yes_or_no(tmp_path: Path) -> None:
    def spec_of(block: str, name: str):
        root = tmp_path / name
        _write_agent(root, name, f"name: {name}\nrole: r\nruntime:\n" + block)
        return FsProfileStore(root, library=None).get(name)

    assert spec_of("  tools: [read]\n", "a1").project_instructions is False
    assert spec_of("  project_instructions: true\n", "a2").project_instructions is True
    for n, value in enumerate(("yes-please", "1", "[true]")):
        with pytest.raises(ProfileError, match="runtime.project_instructions must be true or false"):
            spec_of(f"  project_instructions: {value}\n", f"bad{n}")



def test_models_a_conversation_may_run_on_and_the_tools_by_credential(tmp_path: Path) -> None:
    from crucible.ports.agent.spec import ModelOption

    def spec_of(block: str, name: str = "assistant"):
        root = tmp_path / name
        _write_agent(root, name, f"name: {name}\nrole: r\nruntime:\n" + block)
        return FsProfileStore(root, library=None).get(name)

    spec = spec_of(
        "  provider: openai\n  model: gpt-5\n  tools: [read, bash, send_file]\n"
        "  models:\n    - openai/gpt-5-mini\n    - {model: openai/gpt-5, credential: connection:openai}\n"
        "  tools_by_credential:\n    connection: {except: [bash]}\n", "a1",
    )
    assert spec.models == (ModelOption("openai/gpt-5-mini"), ModelOption("openai/gpt-5", "connection:openai"))
    assert spec.tools_by_credential == (("connection", ("read", "send_file")),)
    assert spec.tools_with("connection:openai") == ("read", "send_file")
    assert spec.tools_with("platform") is None
    assert spec.own_model == "openai/gpt-5"
    assert spec.model_option("openai/gpt-5") == ModelOption("openai/gpt-5")  # the agent's own comes first
    assert spec.model_option("openai/gpt-5-mini") == ModelOption("openai/gpt-5-mini")
    assert spec.model_option("anthropic/claude") is None
    for n, (body, problem) in enumerate([
        ("  models: openai/gpt-5\n", "must be a list"),
        ("  models: [gpt-5]\n", "not a provider/model"),
        ("  models: [{model: openai/gpt-5, credential: token}]\n", "is not a credential"),
        ("  models: [{model: openai/gpt-5, key: x}]\n", "is provider/model, or"),
        ("  tools: [read]\n  tools_by_credential:\n    person: [read]\n", "a credential is platform or connection"),
        ("  tools: [read]\n  tools_by_credential:\n    connection: [bash]\n", "runtime.tools does not"),
    ]):
        with pytest.raises(ProfileError, match=problem):
            spec_of(body, name=f"bad{n}")


def test_a_gateway_the_application_builds_may_be_named_once_it_is_said(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", "name: assistant\nrole: r\nruntime:\n  tools: [read, bash]\n  tools_by_gateway:\n    kiosk: [read]\n")
    with pytest.raises(ProfileError, match="a gateway is one of"):
        FsProfileStore(tmp_path, library=None).get("assistant")
    spec = FsProfileStore(tmp_path, library=None, app_gateways=("kiosk",)).get("assistant")
    assert spec.tools_on("kiosk") == ("read",) and spec.tools_on("slack") is None


def test_tools_by_gateway_narrows_the_agents_list_per_gateway_and_never_widens_it(tmp_path: Path) -> None:
    """A gateway named in the map gets its list, one not named gets the agent's
    whole; a name the agent's list lacks is a profile error, as is a gateway
    nobody has — the agent's list is the ceiling."""
    _write_agent(tmp_path, "assistant", (
        "name: assistant\nrole: r\nruntime:\n  tools: [read, bash, send_file, mcp__notes__*]\n"
        "  tools_by_gateway:\n    slack: [read, mcp__notes__search]\n    http: []\n"
    ))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert spec.tools_by_gateway == (("slack", ("read", "mcp__notes__search")), ("http", ()))
    assert spec.tools_on("slack") == ("read", "mcp__notes__search")  # a server's tool, under its pinned wildcard
    assert spec.tools_on("http") == ()  # named, with nothing: no tool there
    assert spec.tools_on("mattermost") is None  # not named: the agent's own
    for n, (body, problem) in enumerate([
        ("  tools_by_gateway:\n    telegram: [read]\n", "a gateway is one of"),
        ("  tools_by_gateway:\n    slack: [read, write]\n", "runtime.tools does not"),
        ("  tools_by_gateway:\n    slack: [mcp__other__x]\n", "runtime.tools does not"),
        ("  tools_by_gateway: [slack]\n", "must be a mapping"),
        ("  tools_by_gateway:\n    slack: read\n", "must be a list of tool names"),
    ]):
        root = tmp_path / f"case-{n}"
        _write_agent(root, "assistant", f"name: assistant\nrole: r\nruntime:\n  tools: [read, bash, mcp__notes__*]\n{body}")
        with pytest.raises(ProfileError, match=problem):
            FsProfileStore(root, library=None).get("assistant")
    plain = FsProfileStore(tmp_path, library=None).get("assistant")
    assert plain.tools_on("ws") is None


def test_a_gateway_may_be_allowed_everything_except_a_few_tools(tmp_path: Path) -> None:
    """``{except: [...]}`` is unrolled against ``runtime.tools`` as the profile
    loads: the gateway gets every entry but those, so a tool added to the
    agent's list later is there too; an except that names nothing the list
    has, as written, is a profile error."""
    _write_agent(tmp_path, "assistant", (
        "name: assistant\nrole: r\nruntime:\n  tools: [read, bash, gitlab_mr, mcp__notes__*]\n"
        "  tools_by_gateway:\n    slack: {except: [gitlab_mr, mcp__notes__*]}\n    http: {except: []}\n"
    ))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert spec.tools_on("slack") == ("read", "bash")
    assert spec.tools_on("http") == ("read", "bash", "gitlab_mr", "mcp__notes__*")  # nothing taken away, all of it listed
    for n, (body, problem) in enumerate([
        ("  tools_by_gateway:\n    slack: {except: [write]}\n", "does not list as written"),
        ("  tools_by_gateway:\n    slack: {except: [mcp__notes__search]}\n", "does not list as written"),
        ("  tools_by_gateway:\n    slack: {only: [read]}\n", "or {except: \\[names\\]}"),
    ]):
        root = tmp_path / f"except-{n}"
        _write_agent(root, "assistant", f"name: assistant\nrole: r\nruntime:\n  tools: [read, bash, mcp__notes__*]\n{body}")
        with pytest.raises(ProfileError, match=problem):
            FsProfileStore(root, library=None).get("assistant")


def test_the_loop_guard_is_handed_on_as_written_and_off_unless_asked_for(tmp_path: Path) -> None:
    from crucible.profiles.loader import ProfileError

    def load(root: Path, runtime_lines: str):
        _write_agent(root, "assistant", _yaml_with_runtime(runtime_lines))
        return FsProfileStore(root, library=None).get("assistant").loop_guard

    assert load(tmp_path / "default", "") is None  # off by default
    assert load(tmp_path / "plain", "  loop_guard: true\n") is True  # the runtime's defaults
    assert load(tmp_path / "tuned", "  loop_guard: {repeat: 3, calls: 0}\n") == {"repeat": 3, "calls": 0}  # as written: the runtime reads it
    assert load(tmp_path / "off", "  loop_guard: false\n") is None
    assert load(tmp_path / "empty", "  loop_guard: {}\n") is True  # names no limit of its own: the defaults
    for name, bad in (("words", "soon"), ("quoted", "{repeat: '4'}"), ("negative", "{calls: -1}"), ("flag", "{repeat: true}")):
        with pytest.raises(ProfileError, match="true, false or a map of limits to whole numbers"):
            load(tmp_path / name, f"  loop_guard: {bad}\n")


def test_runtime_network_ports_are_read_each_once_and_must_be_ports(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime("  network_ports: [8080, 5432, 8080]\n"))
    assert FsProfileStore(tmp_path, library=None).get("assistant").network_ports == (8080, 5432)
    for bad in ("  network_ports: [https]\n", "  network_ports: [0]\n", "  network_ports: [true]\n", "  network_ports: 443\n"):
        (tmp_path / "agents" / "assistant" / "agent.yaml").write_text(_yaml_with_runtime(bad), encoding="utf-8")
        (tmp_path / "agents" / "assistant" / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
        with pytest.raises(ProfileError, match="runtime.network_ports must be a list of TCP ports"):
            FsProfileStore(tmp_path, library=None).get("assistant")


def test_a_budget_is_read_as_numbers_and_refused_otherwise(tmp_path: Path) -> None:
    from crucible.ports.agent.spec import Budget

    _write_agent(tmp_path, "assistant", _yaml_with_runtime(
        "  budget:\n    tokens_per_turn: 20000\n    usd_per_day: 2.5\n    tokens_per_day_per_person: 50000\n"
    ))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert spec.budget == Budget(tokens_per_turn=20000, usd_per_day=2.5, tokens_per_day_per_person=50000) and spec.budget.daily
    assert build_pi_profile(spec).tokens_per_turn == 20000  # the turn's own budget is the runtime's to hold
    manifest = tmp_path / "agents" / "assistant" / "agent.yaml"
    for body, problem in [
        ("  budget: 5\n", "must be a map of"),
        ("  budget:\n    tokens_per_turn: 1.5\n", "tokens_per_turn must be a whole number"),
        ("  budget:\n    usd_per_day: -1\n", "usd_per_day must be a number of zero or more"),
        ("  budget:\n    coins: 3\n", "unknown keys: coins"),
    ]:
        manifest.write_text(_yaml_with_runtime(body), encoding="utf-8")
        (manifest.parent / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
        with pytest.raises(ProfileError, match=problem):
            FsProfileStore(tmp_path, library=None).get("assistant")
    manifest.write_text(_yaml_with_runtime("  budget:\n    tokens_per_turn: 100\n"), encoding="utf-8")
    only_turn = FsProfileStore(tmp_path, library=None).get("assistant").budget
    assert only_turn.tokens_per_turn == 100 and not only_turn.daily
    assert FsProfileStore(tmp_path, library=None).get("assistant").budget != Budget() and Budget().daily is False


def test_trusted_agents_are_named_with_what_each_is_handed(tmp_path: Path) -> None:
    from crucible.ports.agent.spec import TrustedAgent

    _write_agent(tmp_path, "assistant", _yaml_with_runtime(
        "  trusted_agents:\n    jira:\n      secrets: [jira_token, jira_token]\n      connections: [jira, jira]\n      context: conversation\n    notes: {}\n"
    ))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert spec.trusted_agents == (
        TrustedAgent("jira", secrets=("jira_token",), connections=("jira",), context="conversation"),
        TrustedAgent("notes"),  # everything default: no secrets, no accounts, the task alone
    )
    assert spec.trust_in("jira") is not None and spec.trust_in("coder") is None
    manifest = tmp_path / "agents" / "assistant" / "agent.yaml"
    manifest.write_text(_yaml_with_runtime("  trusted_agents: [jira, notes]\n"), encoding="utf-8")
    (manifest.parent / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    assert [t.name for t in FsProfileStore(tmp_path, library=None).get("assistant").trusted_agents] == ["jira", "notes"]
    for body, problem in [
        ("  trusted_agents: jira\n", "must be a list of agent names or a mapping"),
        ("  trusted_agents:\n    jira:\n      secrets: token\n", "secrets must be a list"),
        ("  trusted_agents:\n    jira:\n      connections: true\n", "connections names the providers handed over"),
        ("  trusted_agents:\n    jira:\n      connections: jira\n", "connections names the providers handed over"),
        ("  trusted_agents:\n    jira:\n      context: thread\n", "context must be one of task, conversation"),
        ("  trusted_agents:\n    jira:\n      files: true\n", "unknown keys: files"),
        ("  delegation_session: forever\n", "delegation_session must be one of per_task, per_conversation"),
    ]:
        manifest.write_text(_yaml_with_runtime(body), encoding="utf-8")
        with pytest.raises(ProfileError, match=problem):
            FsProfileStore(tmp_path, library=None).get("assistant")
    manifest.write_text(_yaml_with_runtime("  delegation_session: per_conversation\n"), encoding="utf-8")
    assert FsProfileStore(tmp_path, library=None).get("assistant").delegation_session == "per_conversation"
    assert FsProfileStore(tmp_path, library=None).get("assistant").trusted_agents == ()


def test_a_headless_agent_says_so_in_one_word(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", "name: assistant\nrole: r\nheadless: true\n")
    assert FsProfileStore(tmp_path, library=None).get("assistant").headless is True
    manifest = tmp_path / "agents" / "assistant" / "agent.yaml"
    manifest.write_text("name: assistant\nrole: r\n", encoding="utf-8")
    (manifest.parent / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    assert FsProfileStore(tmp_path, library=None).get("assistant").headless is False  # the default: somebody talks to it
    manifest.write_text("name: assistant\nrole: r\nheadless: yes please\n", encoding="utf-8")
    with pytest.raises(ProfileError, match="headless must be true or false"):
        FsProfileStore(tmp_path, library=None).get("assistant")


def test_tools_by_gateway_may_narrow_the_turns_on_a_task_another_agent_handed_on(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", (
        "name: assistant\nrole: r\nruntime:\n  tools: [read, bash]\n  tools_by_gateway:\n    delegation: [read]\n"
    ))
    assert FsProfileStore(tmp_path, library=None).get("assistant").tools_on("delegation") == ("read",)


def test_runtime_shared_dirs_are_names_each_once(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime("  shared_dirs: [crm-code, docs, crm-code]\n"))
    assert FsProfileStore(tmp_path, library=None).get("assistant").shared_dirs == ("crm-code", "docs")
    for bad in ("  shared_dirs: [../x]\n", "  shared_dirs: [CRM]\n", "  shared_dirs: crm\n", "  shared_dirs: [a b]\n"):
        (tmp_path / "agents" / "assistant" / "agent.yaml").write_text(_yaml_with_runtime(bad), encoding="utf-8")
        (tmp_path / "agents" / "assistant" / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
        with pytest.raises(ProfileError, match="runtime.shared_dirs must be a list of names"):
            FsProfileStore(tmp_path, library=None).get("assistant")


def test_fallback_on_names_the_failure_texts_that_move_a_turn_on(tmp_path: Path) -> None:
    from crucible.ports.agent import DEFAULT_FALLBACK_ON

    def agent(root: Path, name: str, runtime: str) -> None:
        _write_agent(root, name, _yaml_with_runtime(runtime).replace("name: assistant", f"name: {name}"))

    agent(tmp_path, "plain", "  fallback_models: [other/big]\n")
    agent(tmp_path, "named", "  fallback_models: [other/big]\n  fallback_on: ['no healthy deployments', '^upstream .* down$']\n")
    agent(tmp_path, "none", "  fallback_models: [other/big]\n  fallback_on: []\n")
    store = FsProfileStore(tmp_path, library=None)
    assert store.get("plain").fallback_on == DEFAULT_FALLBACK_ON  # the gateway's wording, unless the profile says
    assert store.get("named").fallback_on == ("no healthy deployments", "^upstream .* down$")
    assert store.get("none").fallback_on == ()
    agent(tmp_path / "b1", "bad", "  fallback_on: ['(']\n")
    with pytest.raises(ProfileError, match=r"fallback_on: '\(' is not a regular expression"):
        FsProfileStore(tmp_path / "b1", library=None).get("bad")
    agent(tmp_path / "b2", "shape", "  fallback_on: nope\n")
    with pytest.raises(ProfileError, match="fallback_on must be a list of regular expressions"):
        FsProfileStore(tmp_path / "b2", library=None).get("shape")


def test_a_trust_may_let_its_tasks_outlive_the_turn(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", _yaml_with_runtime(
        "  trusted_agents:\n    jira: {outlives_turn: true}\n    coder: {}\n"
    ))
    trusts = {t.name: t for t in FsProfileStore(tmp_path, library=None).get("assistant").trusted_agents}
    assert trusts["jira"].outlives_turn is True and trusts["coder"].outlives_turn is False
    _write_agent(tmp_path / "b", "assistant", _yaml_with_runtime("  trusted_agents:\n    jira: {outlives_turn: yes please}\n"))
    with pytest.raises(ProfileError, match="outlives_turn must be true or false"):
        FsProfileStore(tmp_path / "b", library=None).get("assistant")


# --- which runtime, and how it is handed the personality ----------------------------


def test_the_runtime_word_is_checked_against_the_applications_and_defaults_to_its_own(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    _write_agent(tmp_path, "coder", GOOD_YAML.replace("assistant", "coder") + "  kind: other\n")
    store = FsProfileStore(tmp_path, library=None, runtimes=("one", "other"), default_runtime="one")
    assert store.get("assistant").runtime == "one"
    assert store.get("coder").runtime == "other"
    # The default counts as a word even when the list does not repeat it.
    only = FsProfileStore(tmp_path, library=None, runtimes=("other",), default_runtime="one")
    assert (only.get("assistant").runtime, only.get("coder").runtime) == ("one", "other")


def test_a_runtime_word_the_application_has_not_is_refused(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML + "  kind: nowhere\n")
    with pytest.raises(ProfileError, match="runtime.kind 'nowhere' is not one of the runtimes here: one, other"):
        FsProfileStore(tmp_path, library=None, runtimes=("one", "other"), default_runtime="one")
    # An application that offers no choice says so, and still refuses the word.
    with pytest.raises(ProfileError, match="runs agents on one runtime"):
        FsProfileStore(tmp_path, library=None)


def test_an_application_with_one_runtime_leaves_the_word_empty(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    assert FsProfileStore(tmp_path, library=None).get("assistant").runtime == ""


def test_the_system_prompt_mode_is_override_unless_the_profile_says_append(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML)
    _write_agent(tmp_path, "coder", GOOD_YAML.replace("assistant", "coder") + "  system_prompt: append\n")
    store = FsProfileStore(tmp_path, library=None)
    assert store.get("assistant").system_prompt_mode == "override"
    assert store.get("coder").system_prompt_mode == "append"
    assert build_pi_profile(store.get("coder")).system_prompt_mode == "append"


def test_a_system_prompt_mode_that_is_not_one_is_refused(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML + "  system_prompt: replace\n")
    with pytest.raises(ProfileError, match="runtime.system_prompt: system prompt mode 'replace' is not one of override, append"):
        FsProfileStore(tmp_path, library=None)


def test_the_deployments_default_provider_and_model_are_the_default_runtimes(tmp_path: Path) -> None:
    """DEFAULT_PROVIDER/DEFAULT_MODEL and DEFAULT_FALLBACK_MODELS describe the
    default runtime's backend. An agent on another runtime is left to that
    runtime's own default rather than handed a provider it cannot call, or a
    list to fall back on that it would be refused for; one on the default
    runtime, or on none named, gets them as before."""
    _write_agent(tmp_path, "assistant", "name: assistant\nrole: r\n")
    _write_agent(tmp_path, "coder", "name: coder\nrole: r\nruntime:\n  kind: other\n")
    _write_agent(tmp_path, "scribe", "name: scribe\nrole: r\nruntime:\n  kind: one\n")
    store = FsProfileStore(
        tmp_path, library=None, runtimes=("one", "other"), default_runtime="one",
        default_provider="openai-codex", default_model="gpt-5.5", default_fallback_models=("local/small",),
    )
    assert (store.get("assistant").provider, store.get("assistant").model) == ("openai-codex", "gpt-5.5")
    assert (store.get("scribe").provider, store.get("scribe").model) == ("openai-codex", "gpt-5.5")
    assert (store.get("coder").provider, store.get("coder").model) == (None, None)
    assert store.get("assistant").fallback_models == store.get("scribe").fallback_models == ("local/small",)
    assert store.get("coder").fallback_models == ()
    # Its own words are its own, wherever it runs.
    _write_agent(tmp_path, "poet", "name: poet\nrole: r\nruntime:\n  kind: other\n  provider: anthropic\n  model: opus\n")
    store.reload()
    assert (store.get("poet").provider, store.get("poet").model) == ("anthropic", "opus")


@pytest.mark.parametrize("over", [
    {"tools": ("read", "codemode")},
    {"tools": ("read",), "tools_by_gateway": (("slack", ("codemode",)),)},
    {"tools": ("read",), "tools_by_credential": (("connection", ("codemode",)),)},
])
def test_a_pi_agent_naming_codemode_is_not_built(over) -> None:
    spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=Path("/x"), **over)
    with pytest.raises(ValueError, match="codemode is not offered .* run_python"):
        build_pi_profile(spec)


def test_the_loader_takes_a_whole_servers_tools_and_no_other_pattern(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML.replace("tools: [list_agents]", "tools: [read, mcp__github__*, mcp__stands__list]"))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert spec.tools == ("read", "mcp__github__*", "mcp__stands__list")
    for entry in ("mcp__*", "mcp__GitHub__*", "list_*", "mcp__github__*x"):
        _write_agent(tmp_path / entry.replace("*", "s"), "assistant", GOOD_YAML.replace("[list_agents]", f"[{entry}]"))
        with pytest.raises(ProfileError, match="name each tool"):
            FsProfileStore(tmp_path / entry.replace("*", "s"), library=None).get("assistant")
