"""Settings.integrations public-url resolution (auto / default / explicit)."""

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from crucible.config import Settings
from crucible.config.tools import detect_lan_ip
from crucible.ports.agent.runtime import Deltas
from impi.config import ImpiSettings


def _settings(**over) -> Settings:
    # Explicit kwargs override any .env value (init > env in pydantic-settings),
    # so the fields under test are deterministic regardless of the local .env.
    # A local .env may carry a minted INTEGRATIONS_SECRET: the bare endpoints unless a test says otherwise.
    return Settings(**{"integrations_port": 8423, "integrations_secret": "", **over})


def test_public_url_auto_resolves_to_ip_and_port() -> None:
    url = _settings(integrations_public_url="auto").integrations.public_url
    assert url.startswith("http://") and url.endswith(":8423")
    assert "auto" not in url  # the sentinel was resolved, not passed through


def test_public_url_empty_defaults_to_host_containers_internal() -> None:
    url = _settings(integrations_public_url="").integrations.public_url
    assert url == "http://host.containers.internal:8423"


def test_public_url_explicit_is_used_verbatim() -> None:
    url = _settings(integrations_public_url="http://10.0.0.9:8423").integrations.public_url
    assert url == "http://10.0.0.9:8423"


def test_endpoint_urls_join_safely() -> None:
    ints = _settings(integrations_public_url="http://h:8423").integrations
    assert ints.interact_url == "http://h:8423/interact"
    assert ints.dialog_url == "http://h:8423/dialog"
    # a trailing slash on public_url must not double the separator
    trailing = _settings(integrations_public_url="http://h:8423/").integrations
    assert trailing.interact_url == "http://h:8423/interact"


def test_detect_lan_ip_returns_a_host() -> None:
    ip = detect_lan_ip()
    assert isinstance(ip, str) and ip  # a real IP, or the fallback host


def _no_dotenv() -> Settings:
    return Settings(dotenv_path="no-such.env")  # isolate from the real .env


def test_skills_for_unset_is_none(monkeypatch) -> None:
    monkeypatch.delenv("AGENTS_SKILLS__SUPPORT", raising=False)
    assert _no_dotenv().skills_for("support") is None  # unset -> keep agent.yaml


def test_skills_for_csv_parses_to_tuple(monkeypatch) -> None:
    monkeypatch.setenv("AGENTS_SKILLS__SUPPORT", "agent-builder, skill-authoring")
    assert _no_dotenv().skills_for("support") == ("agent-builder", "skill-authoring")


def test_skills_for_empty_disables_all(monkeypatch) -> None:
    monkeypatch.setenv("AGENTS_SKILLS__SUPPORT", "")
    assert _no_dotenv().skills_for("support") == ()  # set-but-empty != unset


def test_an_agents_own_model_endpoint_is_read_key_by_key(monkeypatch) -> None:
    monkeypatch.setenv("AGENTS_LLM_API_KEY__MY_CODER", "cloud-key")
    monkeypatch.setenv("AGENTS_LLM_BASE_URL__MY_CODER", "https://cloud.example/v1")
    monkeypatch.delenv("AGENTS_LLM_MODEL__MY_CODER", raising=False)
    assert _no_dotenv().model_env_for("my-coder") == {
        "LLM_API_KEY": "cloud-key", "LLM_BASE_URL": "https://cloud.example/v1",
    }
    assert _no_dotenv().model_env_for("assistant") == {}  # on the deployment's endpoint


def test_skills_for_uppercases_name_and_maps_hyphen(monkeypatch) -> None:
    monkeypatch.setenv("AGENTS_SKILLS__MY_AGENT", "a")
    assert _no_dotenv().skills_for("my-agent") == ("a",)


def test_command_tokens_fall_back_to_the_unsuffixed_key_for_the_default_agent(
    monkeypatch,
) -> None:
    # Same rule the bot tokens follow: a single-agent deployment configures the
    # default agent without spelling its name anywhere.
    monkeypatch.setenv("COMMAND_TOKENS", "tok-a, tok-b")
    settings = _settings(agent_name="assistant", dotenv_path="/dev/null")

    assert settings.command_tokens_for("assistant") == ("tok-a", "tok-b")
    assert settings.command_tokens_for("support") == ()  # nobody else inherits it


def test_a_per_agent_command_token_wins_over_the_unsuffixed_one(monkeypatch) -> None:
    monkeypatch.setenv("COMMAND_TOKENS", "shared")
    monkeypatch.setenv("AGENTS_COMMAND_TOKENS__ASSISTANT", "own")
    settings = _settings(agent_name="assistant", dotenv_path="/dev/null")

    assert settings.command_tokens_for("assistant") == ("own",)


def test_the_tool_trace_is_on_by_default_and_kept_two_weeks() -> None:
    settings = _settings()
    assert settings.tool_trace_enabled is True
    assert settings.tool_trace_retention_days == 14
    assert settings.tool_trace_after == "nothing"
    assert Settings(_env_file=None, tool_trace_after="BUTTON").tool_trace_after == "button"  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="TOOL_TRACE_AFTER"):
        Settings(_env_file=None, tool_trace_after="vanish")  # pyright: ignore[reportCallIssue]


def test_an_inline_image_needs_a_pixel_cap_above_zero() -> None:
    assert Settings(_env_file=None).inline_image_max_megapixels == 40.0  # pyright: ignore[reportCallIssue]
    assert Settings(_env_file=None, inline_image_max_megapixels=0.5).inline_image_max_megapixels == 0.5  # pyright: ignore[reportCallIssue]
    for refused in (0, -1):
        with pytest.raises(ValidationError, match="inline_image_max_megapixels"):
            Settings(_env_file=None, inline_image_max_megapixels=refused)  # pyright: ignore[reportCallIssue]


def test_the_human_answer_window_must_close_before_the_call_deadline() -> None:
    # Past the extension's own deadline the model is told the call failed; an
    # answer arriving later would run it anyway, beside the retry.
    import pytest

    from crucible.config import TOOL_CALL_DEADLINE_S

    assert _settings(integrations_ui_timeout=TOOL_CALL_DEADLINE_S - 31).integrations.ui_timeout
    with pytest.raises(ValueError, match="INTEGRATIONS_UI_TIMEOUT"):
        _settings(integrations_ui_timeout=TOOL_CALL_DEADLINE_S - 30)


def test_http_callers_are_read_like_ws_services(monkeypatch) -> None:
    monkeypatch.setenv("HTTP_CALLER_TOKEN__MY_APP", "tok")
    monkeypatch.setenv("HTTP_CALLER_AGENTS__MY_APP", "helper, scribe")
    monkeypatch.setenv("HTTP_CALLER_TOKEN__OPEN", "tok2")
    settings = _settings(dotenv_path="/dev/null")
    assert settings.http_port == 8428  # 8427 is the agent containers' relay port
    callers = settings.http_callers()
    assert callers["my-app"] == ("tok", ("helper", "scribe"))
    assert callers["open"] == ("tok2", None)  # unset allowlist = every http agent


def test_the_deltas_a_ws_service_may_be_granted_are_the_operators_to_say(monkeypatch) -> None:
    monkeypatch.setenv("WS_SERVICE_TOKEN__DESK_APP", "t1")
    monkeypatch.setenv("WS_SERVICE_DELTAS__DESK_APP", "text, thoughts")
    monkeypatch.setenv("WS_SERVICE_TOKEN__CHAT", "t2")
    monkeypatch.setenv("WS_SERVICE_DELTAS__CHAT", "text")
    monkeypatch.setenv("WS_SERVICE_TOKEN__QUIET", "t3")
    monkeypatch.setenv("WS_SERVICE_DELTAS__NOBODY", "text")  # no such service: not read
    settings = _settings(dotenv_path="/dev/null")
    assert settings.ws_service_deltas() == {
        "desk-app": Deltas(text=True, thoughts=True), "chat": Deltas(text=True),
    }
    monkeypatch.setenv("WS_SERVICE_DELTAS__QUIET", "text,reasoning")
    with pytest.raises(ValueError, match="WS_SERVICE_DELTAS__QUIET: reasoning is not one of text, thoughts"):
        settings.ws_service_deltas()


def test_the_ws_services_that_may_be_granted_tool_output_are_the_operators_to_say(monkeypatch) -> None:
    monkeypatch.setenv("WS_SERVICE_TOKEN__DESK_APP", "t1")
    monkeypatch.setenv("WS_SERVICE_TOOL_OUTPUT__DESK_APP", "true")
    monkeypatch.setenv("WS_SERVICE_TOKEN__CHAT", "t2")
    monkeypatch.setenv("WS_SERVICE_DELTAS__CHAT", "text")
    monkeypatch.setenv("WS_SERVICE_TOOL_OUTPUT__CHAT", "false")
    monkeypatch.setenv("WS_SERVICE_TOKEN__QUIET", "t3")  # unset: no
    monkeypatch.setenv("WS_SERVICE_TOOL_OUTPUT__NOBODY", "true")  # no such service: not read
    settings = _settings(dotenv_path="/dev/null")
    # One place says what a service may have live: its deltas and its tools' output.
    assert settings.ws_service_deltas() == {"desk-app": Deltas(tool_output=True), "chat": Deltas(text=True)}
    monkeypatch.setenv("WS_SERVICE_TOOL_OUTPUT__QUIET", "sometimes")
    with pytest.raises(ValueError, match="WS_SERVICE_TOOL_OUTPUT__QUIET: 'sometimes' is not a boolean"):
        settings.ws_service_deltas()


def test_the_roots_a_client_may_name_a_folder_within(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("WS_SERVICE_TOKEN__DESK", "t1")
    monkeypatch.setenv("WS_SERVICE_ROOTS__DESK", f"{tmp_path / 'a'}{os.pathsep}{tmp_path / 'b'}{os.pathsep}")
    monkeypatch.setenv("WS_SERVICE_TOKEN__OTHER", "t2")
    monkeypatch.setenv("HTTP_CALLER_TOKEN__PORTAL", "t3")
    monkeypatch.setenv("HTTP_CALLER_ROOTS__PORTAL", str(tmp_path))
    settings = _settings(dotenv_path="/dev/null")
    assert settings.ws_service_roots() == {"desk": (str(tmp_path / "a"), str(tmp_path / "b"))}
    assert settings.http_caller_roots() == {"portal": (str(tmp_path),)}
    monkeypatch.setenv("WS_SERVICE_ROOTS__OTHER", "relative/dir")
    with pytest.raises(ValueError, match="WS_SERVICE_ROOTS__OTHER: a root must be an absolute path"):
        settings.ws_service_roots()


def test_the_secret_sits_between_the_public_url_and_the_endpoint() -> None:
    ints = _settings(
        integrations_public_url="http://h:8423/", integrations_secret="k2Xy8qLmN0pRsTuVwZ"
    ).integrations
    assert ints.interact_url == "http://h:8423/k2Xy8qLmN0pRsTuVwZ/interact"
    assert ints.dialog_url == "http://h:8423/k2Xy8qLmN0pRsTuVwZ/dialog"
    assert ints.command_url("assistant") == "http://h:8423/k2Xy8qLmN0pRsTuVwZ/command/assistant"


@pytest.mark.parametrize("bad", ["a/b-c-d-e-f-g-h-i-j", "with space and more", "short"])
def test_a_secret_that_is_not_path_safe_is_refused(bad: str) -> None:
    with pytest.raises(ValidationError, match="INTEGRATIONS_SECRET"):
        _settings(integrations_secret=bad)


def test_inherited_env_for_mirrors_skills_for(monkeypatch) -> None:
    monkeypatch.delenv("AGENTS_ENV__MY_AGENT", raising=False)
    assert _no_dotenv().inherited_env_for("my-agent") is None
    monkeypatch.setenv("AGENTS_ENV__MY_AGENT", "A, BAR_*")
    assert _no_dotenv().inherited_env_for("my-agent") == ("A", "BAR_*")
    monkeypatch.setenv("AGENTS_ENV__MY_AGENT", "")
    assert _no_dotenv().inherited_env_for("my-agent") == ()


def test_runtime_env_collects_every_axis_key(monkeypatch) -> None:
    """Each overlay that puts a variable into the engine's environment for the
    agents declares it under its own RUNTIME_ENV__ key; nothing merges a list."""
    for key in [k for k in os.environ if k.startswith("RUNTIME_ENV")]:
        monkeypatch.delenv(key, raising=False)
    assert _no_dotenv().runtime_env_names() == ()
    monkeypatch.setenv("RUNTIME_ENV", "A, B")
    monkeypatch.setenv("RUNTIME_ENV__BROWSER", "BROWSER_CDP_URL")
    monkeypatch.setenv("RUNTIME_ENV__SECRETS", "SECRET_BROKER_*, A")
    assert set(_no_dotenv().runtime_env_names()) == {"A", "B", "BROWSER_CDP_URL", "SECRET_BROKER_*"}


def test_tool_approvers_parse_to_a_tuple_and_default_to_nobody_named() -> None:
    assert _settings().tools.approvers == ()
    assert _settings(tool_approvers="U1, U2,").tools.approvers == ("U1", "U2")


def test_runtime_env_refuses_a_pattern_that_would_hand_over_everything(monkeypatch) -> None:
    """Refused as the settings load, naming the key — not when the first
    process is built."""
    for key in [k for k in os.environ if k.startswith("RUNTIME_ENV")]:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError, match="RUNTIME_ENV"):
        _settings(runtime_env="*")
    monkeypatch.setenv("RUNTIME_ENV__BROWSER", "AGENTS_*")
    with pytest.raises(ValueError, match="RUNTIME_ENV__BROWSER"):
        _no_dotenv()


def test_an_axis_key_in_the_environment_overrides_the_env_file(tmp_path, monkeypatch) -> None:
    for key in [k for k in os.environ if k.startswith("RUNTIME_ENV")]:
        monkeypatch.delenv(key, raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text("RUNTIME_ENV__BROWSER=FROM_FILE\nRUNTIME_ENV__OTHER=KEPT\n")
    monkeypatch.setenv("RUNTIME_ENV__BROWSER", "FROM_ENV")
    names = Settings(dotenv_path=str(dotenv)).runtime_env_names()
    assert set(names) == {"FROM_ENV", "KEPT"}


def test_runtime_confinement_defaults_to_conversation_and_refuses_anything_else() -> None:
    assert _settings().runtime_confinement == "conversation"
    with pytest.raises(ValidationError, match="RUNTIME_CONFINEMENT"):
        _settings(runtime_confinement="strict")


def test_the_mechanism_is_landlock_unless_gvisor_is_named(tmp_path: Path) -> None:
    from crucible.confinement import GVisor, Landlock

    assert isinstance(_settings().confinement_mechanism(), Landlock)
    chosen = _settings(
        runtime_confinement_mechanism="gvisor", data_dir=str(tmp_path / "data"),
        runtime_gvisor_bin="/opt/gvisor/runsc", runtime_gvisor_platform="kvm",
        runtime_gvisor_network="host", runtime_gvisor_dns="10.0.0.2, 1.1.1.1",
    ).confinement_mechanism()
    assert chosen == GVisor(
        work_dir=(tmp_path / "data" / "sandboxes").resolve(), program="/opt/gvisor/runsc",
        platform="kvm", network="host", dns=("10.0.0.2", "1.1.1.1"),
    )
    with pytest.raises(ValidationError, match="RUNTIME_CONFINEMENT_MECHANISM"):
        _settings(runtime_confinement_mechanism="bubblewrap")
    with pytest.raises(ValidationError, match="RUNTIME_GVISOR_NETWORK"):
        _settings(runtime_gvisor_network="none")
    # What goes into every sandbox's resolver file is checked where it is set:
    # a sandbox would start with it, and resolve nothing.
    for wrong in ("dns.example.com", "10.0.0.2;1.1.1.1", "::1", "127.0.0.53"):
        with pytest.raises(ValidationError, match="RUNTIME_GVISOR_DNS"):
            _settings(runtime_gvisor_dns=wrong)


def test_confinement_for_reads_the_per_agent_key(monkeypatch) -> None:
    monkeypatch.delenv("AGENTS_CONFINEMENT__MY_AGENT", raising=False)
    assert _no_dotenv().confinement_for("my-agent") is None
    monkeypatch.setenv("AGENTS_CONFINEMENT__MY_AGENT", "off")
    assert _no_dotenv().confinement_for("my-agent") == "off"


def test_default_fallback_models_are_checked_as_the_settings_load() -> None:
    assert _settings(default_fallback_models="a/x, b/y/z").default_fallback_model_refs() == ("a/x", "b/y/z")
    assert _settings().default_fallback_model_refs() == ()
    with pytest.raises(ValidationError, match="DEFAULT_FALLBACK_MODELS"):
        _settings(default_fallback_models="a/x,just-a-model")


def test_fallback_models_for_reads_the_per_agent_key(monkeypatch) -> None:
    monkeypatch.delenv("AGENTS_FALLBACK_MODELS__MY_AGENT", raising=False)
    assert _no_dotenv().fallback_models_for("my-agent") is None
    monkeypatch.setenv("AGENTS_FALLBACK_MODELS__MY_AGENT", "a/x,b/y")
    assert _no_dotenv().fallback_models_for("my-agent") == ("a/x", "b/y")
    monkeypatch.setenv("AGENTS_FALLBACK_MODELS__MY_AGENT", "")
    assert _no_dotenv().fallback_models_for("my-agent") == ()  # set and empty: no fallback
    monkeypatch.setenv("AGENTS_FALLBACK_MODELS__MY_AGENT", "nope")
    with pytest.raises(ValueError, match="^AGENTS_FALLBACK_MODELS__MY_AGENT"):
        _no_dotenv().fallback_models_for("my-agent")


def test_a_default_provider_needs_a_default_model() -> None:
    with pytest.raises(ValidationError, match="DEFAULT_PROVIDER is set .* but DEFAULT_MODEL is not"):
        _settings(default_provider="openai-codex", default_model="")
    assert _settings(default_provider="openai-codex", default_model="gpt-5.5").default_model == "gpt-5.5"
    assert _settings(default_provider="", default_model="gpt-5.5").default_provider == ""  # a model alone is fine
    assert _settings(default_provider=" ", default_model="").default_provider == " "  # blank is unset


def test_a_support_provider_needs_a_model_from_somewhere() -> None:
    def impi(**over) -> ImpiSettings:
        return ImpiSettings(_env_file=None, integrations_port=8423, **over)  # pyright: ignore[reportCallIssue]

    with pytest.raises(ValidationError, match="SUPPORT_PROVIDER is set .* but SUPPORT_MODEL is not"):
        impi(support_provider="openai-codex", default_model="")
    assert impi(support_provider="openai-codex", support_model="gpt-5.5").support_model == "gpt-5.5"
    # Each falls back on its own: the default model completes it.
    assert impi(support_provider="openai-codex", default_model="gpt-5.5").support_provider == "openai-codex"


# --- reactions as commands --------------------------------------------------------


def test_reaction_commands_are_an_emoji_to_command_map(monkeypatch) -> None:
    monkeypatch.delenv("AGENTS_REACTION_COMMANDS__ASSISTANT", raising=False)
    settings = _settings(
        agent_name="assistant", dotenv_path="/dev/null",
        reaction_commands=":eyes:=summarize, white_check_mark = /done ,tada",
    )
    assert settings.reaction_commands_for("assistant") == {
        "eyes": "summarize", "white_check_mark": "done", "tada": "tada",
    }


def test_reaction_commands_are_per_agent_and_the_global_map_is_the_default_agents_only(monkeypatch) -> None:
    # Every agent in a channel sees every reaction there: a map that applied
    # to all of them would start all of them on one emoji.
    monkeypatch.setenv("AGENTS_REACTION_COMMANDS__RESEARCHER", "mag=search")
    monkeypatch.delenv("AGENTS_REACTION_COMMANDS__ASSISTANT", raising=False)
    monkeypatch.delenv("AGENTS_REACTION_COMMANDS__OTHER", raising=False)
    settings = _settings(agent_name="assistant", dotenv_path="/dev/null", reaction_commands="eyes=summarize")
    assert settings.reaction_commands_for("researcher") == {"mag": "search"}
    assert settings.reaction_commands_for("assistant") == {"eyes": "summarize"}
    assert settings.reaction_commands_for("other") == {}
    monkeypatch.setenv("AGENTS_REACTION_COMMANDS__ASSISTANT", "")
    assert settings.reaction_commands_for("assistant") == {}  # set and empty: none, not the global


def test_a_reaction_command_entry_that_is_not_emoji_equals_word_is_refused(monkeypatch) -> None:
    monkeypatch.setenv("AGENTS_REACTION_COMMANDS__ASSISTANT", "eyes=sum marize")
    with pytest.raises(ValueError, match="^AGENTS_REACTION_COMMANDS__ASSISTANT"):
        _no_dotenv().reaction_commands_for("assistant")
    monkeypatch.setenv("AGENTS_REACTION_COMMANDS__ASSISTANT", "not an emoji=x")
    with pytest.raises(ValueError, match="emoji name"):
        _no_dotenv().reaction_commands_for("assistant")
    # A bare emoji whose name is not a command word has to be given one.
    monkeypatch.setenv("AGENTS_REACTION_COMMANDS__ASSISTANT", "+1")
    with pytest.raises(ValueError, match="command word"):
        _no_dotenv().reaction_commands_for("assistant")
    # The global map is checked as the settings load, like its siblings.
    with pytest.raises(ValidationError, match="REACTION_COMMANDS"):
        _settings(agent_name="assistant", dotenv_path="/dev/null", reaction_commands="=x")


def test_a_callers_name_may_not_carry_the_conversation_keys_separator(monkeypatch, tmp_path) -> None:
    # The name is the realm, the realm prefixes every conversation key as
    # `realm:conversation`: a colon in it would be unreadable from the other end.
    env = tmp_path / "callers.env"
    env.write_text("HTTP_CALLER_TOKEN__A:B=tok\n")
    settings = _settings(dotenv_path=str(env))
    with pytest.raises(ValueError, match="must not contain ':'"):
        settings.http_callers()


def test_a_replica_url_is_normalised_and_must_be_an_http_address() -> None:
    assert _settings(replica_url=" http://10.0.3.7:8428/ ").replica_url == "http://10.0.3.7:8428"
    assert _settings(replica_url="http://10.0.3.7:8428", replica_token="s").replicated is True
    assert _settings(replica_url="http://10.0.3.7:8428").replicated is False  # no token
    with pytest.raises(ValidationError, match="REPLICA_URL"):
        _settings(replica_url="10.0.3.7:8428")


def test_an_mcp_servers_secret_is_read_from_the_environment_then_the_env_file(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("MCP_GITHUB_TOKEN=from-file\nMCP_OTHER=file-only\n")
    monkeypatch.setenv("MCP_GITHUB_TOKEN", "from-env")
    values = _settings(dotenv_path=str(env_file)).mcp_values()
    assert values["MCP_GITHUB_TOKEN"] == "from-env" and values["MCP_OTHER"] == "file-only"


def test_where_a_direct_message_is_answered_and_whether_the_slack_bot_is_an_agent_are_per_agent(monkeypatch) -> None:
    """Both default to the plain bot — answered at the top, no session marked —
    and either may be set for every agent or for one."""
    from crucible.config import Settings

    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert (settings.dm_replies, settings.slack_agent_sessions) == ("top", False)
    assert settings.dm_replies_for("assistant") == "top" and settings.slack_agent_sessions_for("assistant") is False
    monkeypatch.setenv("AGENTS_DM_REPLIES__HELPER", "thread")
    monkeypatch.setenv("AGENTS_SLACK_AGENT_SESSIONS__HELPER", "true")
    assert settings.dm_replies_for("helper") == "thread" and settings.slack_agent_sessions_for("helper") is True
    assert settings.dm_replies_for("assistant") == "top"  # another agent keeps the engine's own
    assert Settings(_env_file=None, dm_replies="thread").dm_replies_for("assistant") == "thread"  # pyright: ignore[reportCallIssue]
    assert Settings(_env_file=None, slack_agent_sessions=True).slack_agent_sessions_for("assistant") is True  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="DM_REPLIES"):
        Settings(_env_file=None, dm_replies="sideways")  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("AGENTS_DM_REPLIES__HELPER", "nowhere")
    with pytest.raises(ValueError, match="AGENTS_DM_REPLIES__HELPER"):
        settings.dm_replies_for("helper")
    monkeypatch.setenv("AGENTS_SLACK_AGENT_SESSIONS__HELPER", "maybe")
    with pytest.raises(ValueError, match="AGENTS_SLACK_AGENT_SESSIONS__HELPER"):
        settings.slack_agent_sessions_for("helper")


def test_the_stop_command_is_a_word_or_nothing() -> None:
    from crucible.config import Settings

    assert Settings(_env_file=None).stop_command == "stop"  # pyright: ignore[reportCallIssue]
    assert Settings(_env_file=None, stop_command="/halt").stop_command == "halt"  # pyright: ignore[reportCallIssue]
    assert Settings(_env_file=None, stop_command="").stop_command == ""  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="STOP_COMMAND"):
        Settings(_env_file=None, stop_command="Stop now")  # pyright: ignore[reportCallIssue]


def test_runtime_network_ports_default_to_the_web_and_refuse_what_is_not_a_port() -> None:
    assert _settings().confined_network_ports() == (443, 80)
    assert _settings(runtime_network_ports="").confined_network_ports() == ()  # the network is not restricted
    assert _settings(runtime_network_ports=" 443, 8080,443 ,22 ").confined_network_ports() == (443, 8080, 22)
    for bad in ("https", "0", "65536", "443;80"):
        with pytest.raises(ValidationError, match="RUNTIME_NETWORK_PORTS"):
            _settings(runtime_network_ports=bad)


def test_the_shared_dirs_root_defaults_under_the_data_dir() -> None:
    from pathlib import Path

    assert _settings(data_dir="/srv/impi").resolved_shared_dirs_root == Path("/srv/impi/shared").resolve()  # /srv may be a link
    assert _settings(shared_dirs_root="/mnt/shared").resolved_shared_dirs_root == Path("/mnt/shared").resolve()
    assert _settings(data_dir="data").resolved_shared_dirs_root.is_absolute()  # handed to processes elsewhere


def test_the_grant_ceiling_by_gateway_is_read_as_pairs(tmp_path) -> None:
    from crucible.config.tools import _seconds_by_gateway

    assert _seconds_by_gateway("") == {}
    assert _seconds_by_gateway("slack=900, MCP=0,") == {"slack": 900, "mcp": 0}
    for bad in ("slack", "slack=", "=5", "slack=a lot"):
        with pytest.raises(ValueError, match="TOOL_MAX_GRANT_S_BY_GATEWAY"):
            _seconds_by_gateway(bad)
    with pytest.raises(ValueError, match="not a gateway"):
        _seconds_by_gateway("slak=0")  # a ceiling on a misspelt gateway would guard nothing
    assert _seconds_by_gateway("delegation=0") == {"delegation": 0}
    assert _seconds_by_gateway("kiosk=60", ("kiosk",)) == {"kiosk": 60}


def test_an_applications_own_gateways_are_kinds_of_its_own_checked_as_the_settings_load() -> None:
    assert _settings(app_gateways=" Kiosk, chat-2 ,kiosk").app_gateway_kinds() == ("kiosk", "chat-2")
    assert _settings().app_gateway_kinds() == ()
    for bad, said in (("slack", "the engine's own already"), ("two words", "not a gateway kind"), ("2kiosk", "not a gateway kind"), ("delegation", "own already")):
        with pytest.raises(ValueError, match=f"APP_GATEWAYS: .*{said}"):
            _settings(app_gateways=bad)


def test_the_model_proxys_upstreams_are_read_per_connections_provider(monkeypatch) -> None:
    from crucible.config import ModelUpstream

    monkeypatch.setenv("MODEL_PROXY_ENABLED", "true")
    monkeypatch.setenv("MODEL_PROXY_URL__OPENAI_PERSONAL", "https://api.openai.com/v1")
    monkeypatch.setenv("MODEL_PROXY_URL__ANTHROPIC", "https://api.anthropic.com ")
    monkeypatch.setenv("MODEL_PROXY_AUTH__ANTHROPIC", "x-api-key")
    monkeypatch.setenv("MODEL_PROXY_URL__EMPTY", "")
    settings = _settings(dotenv_path="/dev/null")
    assert settings.tools.model_proxy_enabled is True
    assert settings.model_proxy_upstreams() == {
        "openai-personal": ModelUpstream("https://api.openai.com/v1"),
        "anthropic": ModelUpstream("https://api.anthropic.com", auth="x-api-key"),
    }
    assert _settings(dotenv_path="/dev/null", model_proxy_enabled=False).tools.model_proxy_enabled is False


def test_the_runtimes_knobs_are_read_by_their_new_names(monkeypatch) -> None:
    monkeypatch.setenv("RUNTIME_SESSION_IDLE_TTL", "5")
    monkeypatch.setenv("PI_TIMEOUT", "1")  # a name from before v0.62.0: not read
    settings = _settings(dotenv_path="/dev/null")
    assert settings.runtime_session_idle_ttl == 5.0
    assert settings.runtime_timeout == 180.0


def test_memory_lives_under_sessions_and_the_former_directory_is_named_only_by_default() -> None:
    by_default = _settings(dotenv_path="/dev/null", data_dir="/srv/data")
    assert by_default.resolved_session_dir == Path("/srv/data/sessions")
    assert by_default.former_session_dir == Path("/srv/data/pi-sessions")
    named = _settings(dotenv_path="/dev/null", data_dir="/srv/data", runtime_session_dir="/mnt/memory")
    assert named.resolved_session_dir == Path("/mnt/memory")
    assert named.former_session_dir is None


def test_the_default_runtime_is_one_of_the_runtimes_there_are(tmp_path: Path) -> None:
    assert _settings(default_runtime="pi").default_runtime == "pi"
    assert _settings(default_runtime=" Claude ").default_runtime == "claude"
    assert _settings(default_runtime="codex").default_runtime == "codex"
    with pytest.raises(ValidationError, match="DEFAULT_RUNTIME: 'hermes' is not one of pi, claude, codex"):
        _settings(default_runtime="hermes")
    # The adapters' homes live beside the conversation memory, in the data directory.
    settings = _settings(data_dir=str(tmp_path / "data"))
    assert settings.resolved_homes_dir == tmp_path / "data" / "homes"
    # The binaries' defaults, read off the fields: a local .env may point either elsewhere.
    fields = type(settings).model_fields
    assert fields["claude_acp_bin"].default == "claude-agent-acp" and fields["pi_bin"].default == "pi"
    assert fields["codex_acp_bin"].default == "codex-acp" and fields["antigravity_bin"].default == "agy"


def test_no_two_parts_of_the_settings_give_anything_the_same_name() -> None:
    """Settings is its parts together. A field, a validator or a method named
    in two of them would be one of the two — the other dropped without a word
    by the class and by every linter, each of which sees one part at a time."""
    from crucible.config.base import SettingsPart

    parts = [part for part in Settings.__mro__ if issubclass(part, SettingsPart) and part is not Settings]
    assert len(parts) == 6 and parts[-1] is SettingsPart

    def own(part: type) -> set[str]:
        names = set(vars(part)) | set(vars(part).get("__annotations__", {}))
        return {name for name in names if not (name.startswith("__") and name.endswith("__"))} - {
            "model_config", "_abc_impl",
        }

    seen: dict[str, str] = {}
    for part in parts:
        for name in sorted(own(part)):
            assert name not in seen, f"{name} is in {seen[name]} and in {part.__name__}"
            seen[name] = part.__name__
    assert {"runtime_confinement", "gateway", "tool_enabled", "scheduler_enabled", "db_url", "data_dir"} <= set(seen)
