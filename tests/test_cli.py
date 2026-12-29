"""Offline tests for the `impi` CLI: non-interactive `agent add` against temp
dirs with the network provisioning stubbed out."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import impi.cli as cli
from impi.provisioning import BotCredentials, ProvisioningError


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point every settings source at the temp dir so tests never read the
    developer's real .env or environment."""
    env_file = tmp_path / ".env"
    env_file.write_text("GATEWAY=mattermost\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DOTENV_PATH", str(env_file))
    monkeypatch.setenv("AGENTS_PATH", str(tmp_path / "profiles"))
    for var in ("MATTERMOST_URL", "TOOL_CREATE_AGENT_ADMIN_TOKEN", "GATEWAY"):
        monkeypatch.delenv(var, raising=False)
    return env_file


def _read_env(env_file: Path) -> str:
    return env_file.read_text()


async def _fake_provision(url, admin_token, *, username, **kwargs):
    return BotCredentials(user_id="uid", username=username, token="minted-token", team="t")


def test_agent_add_provisions_bot_and_writes_everything(tmp_path, monkeypatch, _isolated_env):
    calls = {}

    async def spy(url, admin_token, *, username, **kwargs):
        calls["url"], calls["admin"], calls["username"] = url, admin_token, username
        return await _fake_provision(url, admin_token, username=username, **kwargs)

    monkeypatch.setattr(cli.prov, "provision_mm_bot", spy)
    rc = cli.main([
        "agent", "add", "--name", "helper", "--role", "helps out",
        "--mm-url", "http://mm:8065", "--admin-token", "admin-pat", "--yes",
    ])
    assert rc == 0
    assert calls == {"url": "http://mm:8065", "admin": "admin-pat", "username": "helper"}
    profile = tmp_path / "profiles" / "agents" / "helper" / "agent.yaml"
    assert profile.exists()
    content = _read_env(_isolated_env)
    assert "AGENTS_MM_TOKEN__HELPER=minted-token" in content
    assert "AGENTS_GATEWAY__HELPER" not in content  # matches the global gateway


def test_agent_add_with_manual_bot_token_skips_provisioning(tmp_path, monkeypatch, _isolated_env):
    async def boom(*a, **k):
        raise AssertionError("must not auto-provision when --bot-token is given")

    monkeypatch.setattr(cli.prov, "provision_mm_bot", boom)
    rc = cli.main([
        "agent", "add", "--name", "manual", "--role", "r",
        "--bot-token", "pasted-token", "--yes",
    ])
    assert rc == 0
    assert "AGENTS_MM_TOKEN__MANUAL=pasted-token" in _read_env(_isolated_env)


def test_agent_add_writes_gateway_override_when_it_differs(tmp_path, monkeypatch, _isolated_env):
    _isolated_env.write_text("GATEWAY=slack\n")
    monkeypatch.setattr(cli.prov, "provision_mm_bot", _fake_provision)
    rc = cli.main([
        "agent", "add", "--name", "mm-agent", "--role", "r",
        "--gateway", "mattermost", "--admin-token", "pat", "--yes",
    ])
    assert rc == 0
    content = _read_env(_isolated_env)
    assert "AGENTS_MM_TOKEN__MM_AGENT=minted-token" in content
    assert "AGENTS_GATEWAY__MM_AGENT=mattermost" in content


def test_agent_add_slack_writes_token_pair(tmp_path, _isolated_env):
    rc = cli.main([
        "agent", "add", "--name", "slacky", "--role", "r", "--gateway", "slack",
        "--slack-bot-token", "xoxb-1", "--slack-app-token", "xapp-1", "--yes",
    ])
    assert rc == 0
    content = _read_env(_isolated_env)
    assert "AGENTS_SLACK_BOT_TOKEN__SLACKY=xoxb-1" in content
    assert "AGENTS_SLACK_APP_TOKEN__SLACKY=xapp-1" in content
    assert "AGENTS_GATEWAY__SLACKY=slack" in content  # global default is mattermost


def test_agent_add_requires_credentials_in_yes_mode(_isolated_env):
    rc = cli.main(["agent", "add", "--name", "x", "--role", "r", "--yes"])
    assert rc == 2
    assert "AGENTS_MM_TOKEN__X" not in _read_env(_isolated_env)


def test_agent_add_rejects_bad_slug(_isolated_env):
    rc = cli.main(["agent", "add", "--name", "Bad Name", "--role", "r",
                   "--bot-token", "t", "--yes"])
    assert rc == 2


def test_agent_add_surfaces_provisioning_error(tmp_path, monkeypatch, _isolated_env):
    async def fail(*a, **k):
        raise ProvisioningError("username taken")

    monkeypatch.setattr(cli.prov, "provision_mm_bot", fail)
    rc = cli.main(["agent", "add", "--name", "dup", "--role", "r",
                   "--admin-token", "pat", "--yes"])
    assert rc == 2
    assert "AGENTS_MM_TOKEN__DUP" not in _read_env(_isolated_env)


def test_provision_support_writes_support_token(tmp_path, monkeypatch, _isolated_env):
    monkeypatch.setattr(cli.prov, "provision_mm_bot", _fake_provision)
    rc = cli.main(["provision", "support", "--admin-token", "pat", "--yes"])
    assert rc == 0
    assert "AGENTS_MM_TOKEN__SUPPORT=minted-token" in _read_env(_isolated_env)


def test_mm_bootstrap_token_prints_only_the_token(monkeypatch, capsys, _isolated_env):
    async def fake_pat(url, login_id, password, **kwargs):
        assert (url, login_id, password) == ("http://mm:8065", "admin", "s3cret")
        return "the-pat", "admin-uid"

    monkeypatch.setattr(cli.prov, "mm_admin_pat", fake_pat)
    monkeypatch.setattr(cli.sys, "stdin", __import__("io").StringIO("s3cret\n"))
    rc = cli.main(["mm", "bootstrap-token", "--url", "http://mm:8065",
                   "--login-id", "admin", "--password-stdin"])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == "the-pat\n"  # stdout is machine-readable: token only
    assert "admin-uid" in captured.err


def test_agent_add_ws_writes_only_gateway_override(tmp_path, _isolated_env):
    rc = cli.main(["agent", "add", "--name", "wsbot", "--role", "r",
                   "--gateway", "ws", "--yes"])
    assert rc == 0
    content = _read_env(_isolated_env)
    assert "AGENTS_GATEWAY__WSBOT=ws" in content
    assert "AGENTS_MM_TOKEN__WSBOT" not in content  # no per-agent ws credentials
    assert (tmp_path / "profiles" / "agents" / "wsbot" / "agent.yaml").exists()


def test_ws_add_service_registers_token_and_allowlist(capsys, _isolated_env):
    rc = cli.main(["ws", "add-service", "my-svc", "--agents", "wsbot,scribe"])
    assert rc == 0
    content = _read_env(_isolated_env)
    assert "WS_SERVICE_TOKEN__MY_SVC=" in content
    assert "WS_SERVICE_AGENTS__MY_SVC=" in content and "wsbot,scribe" in content
    token_line = next(
        line for line in content.splitlines()
        if line.startswith("WS_SERVICE_TOKEN__MY_SVC=")
    )
    token = token_line.split("=", 1)[1]
    assert len(token) == 48  # token_hex(24)
    assert token in capsys.readouterr().out  # printed once for the operator


def test_ws_add_service_rejects_bad_names(_isolated_env):
    assert cli.main(["ws", "add-service", "Bad Name"]) == 2


# --- impi task ----------------------------------------------------------------


def _task_db(tmp_path, monkeypatch):
    """A throwaway engine database with one conversation the CLI can schedule in."""
    from crucible.ports.chat.types import KIND_DM
    from crucible.store.sql import SqlStore, sqlite_url

    monkeypatch.setenv("DOTENV_PATH", "/dev/null")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCHEDULER_TIMEZONE", "Europe/Belgrade")
    async def one_conversation() -> None:
        store = SqlStore(sqlite_url(tmp_path / "impi.db"))
        try:
            await store.get_or_create("assistant", "ch1", "dm1", KIND_DM, "u1")
        finally:
            await store.close()

    asyncio.run(one_conversation())


def test_task_add_echoes_the_next_fire_times(tmp_path, monkeypatch, capsys) -> None:
    _task_db(tmp_path, monkeypatch)

    code = cli.main([
        "task", "add", "--agent", "assistant", "--conversation", "dm1",
        "--name", "digest", "--prompt", "summarize", "--schedule", "0 9 * * 1-5",
    ])

    out = capsys.readouterr().out
    assert code == 0
    assert "digest" in out and "(Europe/Belgrade)" in out
    assert out.count("Europe/Belgrade") == 3  # the next three, read back


def test_task_add_names_the_conversations_it_knows(tmp_path, monkeypatch, capsys) -> None:
    _task_db(tmp_path, monkeypatch)

    code = cli.main([
        "task", "add", "--agent", "assistant", "--conversation", "nowhere",
        "--name", "x", "--prompt", "y", "--schedule", "every 1h",
    ])

    assert code == 1
    assert "known: dm1" in capsys.readouterr().err


def test_a_schedule_that_does_not_parse_is_a_message_not_a_traceback(
    tmp_path, monkeypatch, capsys
) -> None:
    _task_db(tmp_path, monkeypatch)

    code = cli.main([
        "task", "add", "--agent", "assistant", "--conversation", "dm1",
        "--name", "x", "--prompt", "y", "--schedule", "every 5s",
    ])

    assert code == 1
    assert "at least 60s" in capsys.readouterr().err


def test_task_run_now_only_asks_the_engine(tmp_path, monkeypatch, capsys) -> None:
    # The CLI container has no gateways: it moves the schedule, the engine runs it.
    from crucible.store.sql import SqlStore, sqlite_url

    _task_db(tmp_path, monkeypatch)
    cli.main([
        "task", "add", "--agent", "assistant", "--conversation", "dm1",
        "--name", "digest", "--prompt", "p", "--schedule", "every 1h",
    ])
    capsys.readouterr()

    assert cli.main(["task", "run-now", "digest"]) == 0

    async def read_back() -> None:
        store = SqlStore(sqlite_url(tmp_path / "impi.db"))
        try:
            task = await store.find_task("assistant", "digest")
            assert task is not None and task.due_at is not None
            assert await store.list_runs(task.id) == []  # nothing ran here
        finally:
            await store.close()

    asyncio.run(read_back())


def test_task_status_tells_an_untouched_database_apart(tmp_path, monkeypatch, capsys) -> None:
    _task_db(tmp_path, monkeypatch)

    code = cli.main(["task", "status"])

    assert code == 1
    assert "has ever ticked" in capsys.readouterr().out


def test_task_status_says_off_when_the_scheduler_is_disabled(
    tmp_path, monkeypatch, capsys
) -> None:
    _task_db(tmp_path, monkeypatch)
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")

    code = cli.main(["task", "status"])

    assert code == 0  # off on purpose is not a failure
    assert "turned off" in capsys.readouterr().out


def test_an_unknown_task_is_reported_once_not_raised(tmp_path, monkeypatch, capsys) -> None:
    _task_db(tmp_path, monkeypatch)

    assert cli.main(["task", "show", "ghost"]) == 1
    assert "no task 'ghost'" in capsys.readouterr().err


def test_sessions_read_the_database_the_engine_writes(
    tmp_path, monkeypatch, capsys
) -> None:
    # The library's own entry point resolves crucible's default filename; run
    # against an impi deployment it opens a file nobody writes.
    _task_db(tmp_path, monkeypatch)

    assert cli.main(["sessions", "list"]) == 0

    assert "dm1" in capsys.readouterr().out
    assert not (tmp_path / "agent.db").exists()


def test_a_conversation_is_deleted_even_when_the_agents_profiles_cannot_be_read(
    tmp_path, monkeypatch, capsys
) -> None:
    """Forgetting goes by the agent's runtime, which its profile names — but a
    broken agent.yaml, or no agents directory at all, must not keep a
    conversation from being deleted: it is said, and the memory goes as files."""
    _task_db(tmp_path, monkeypatch)
    broken = tmp_path / "profiles" / "agents" / "assistant"
    broken.mkdir(parents=True)
    (broken / "agent.yaml").write_text("name: [unclosed\n")
    memory = tmp_path / "sessions" / "assistant"

    assert cli.main(["sessions", "purge-idle", "--days", "1"]) == 0
    assert cli.main(["sessions", "delete", "assistant", "dm1"]) == 0

    out = capsys.readouterr().out
    assert "profiles cannot be read" in out and "deleted assistant/dm1" in out
    assert not memory.exists() or not any(memory.iterdir())


def test_deleting_a_task_with_no_terminal_to_ask_refuses_instead_of_raising(
    tmp_path, monkeypatch, capsys
) -> None:
    _task_db(tmp_path, monkeypatch)
    cli.main([
        "task", "add", "--agent", "assistant", "--conversation", "dm1",
        "--name", "digest", "--prompt", "summarize", "--schedule", "every 1h",
    ])
    monkeypatch.setattr("builtins.input", _no_terminal)

    code = cli.main(["task", "rm", "digest"])

    assert code == 1
    assert "--yes" in capsys.readouterr().out
    assert cli.main(["task", "show", "digest"]) == 0  # still there


def _no_terminal(_prompt: str = "") -> str:
    raise EOFError


def test_skill_install_bundled_resolves_a_shipped_skill(tmp_path, _isolated_env):
    """--bundled names a skill that ships in the image, so nobody has to know
    where inside the package it lives."""
    library = tmp_path / "skills"
    rc = cli.main([
        "skill", "install", "--bundled", "web-browsing",
        "--skills-dir", str(library), "--yes",
    ])
    assert rc == 0
    assert (library / "web-browsing" / "SKILL.md").is_file()


def test_skill_install_bundled_names_what_is_available(capsys, tmp_path, _isolated_env):
    """A typo answers with the list rather than a path the operator never typed."""
    rc = cli.main([
        "skill", "install", "--bundled", "no-such-skill",
        "--skills-dir", str(tmp_path / "skills"), "--yes",
    ])
    assert rc == 2
    assert "web-browsing" in capsys.readouterr().err


def test_skill_install_bundled_refuses_a_name_that_is_a_path(capsys, tmp_path, _isolated_env):
    """The tool behind this takes the name from a model, so the resolved
    directory is checked back against its parent — joining a caller's string
    onto a path is how `../something` becomes a skill source.

    The traversal used here lands on a real skill directory that is deliberately
    NOT part of the bundled set (one of the support agent's own), so the refusal
    can only come from the parent check: a target with no SKILL.md would be
    turned away by the existence test alone and prove nothing."""
    rc = cli.main([
        "skill", "install", "--bundled",
        "../builtin_agents/agents/support/skills/ward",
        "--skills-dir", str(tmp_path / "skills"), "--yes",
    ])
    assert rc == 2
    assert "no bundled skill" in capsys.readouterr().err
    assert not (tmp_path / "skills" / "ward").exists()


# --- the CLI reads the same profiles the engine does -------------------------
#
# Both commands below construct a profile store of their own, and both forgot to
# give it the skill library. The store works perfectly until a profile happens to
# name a `registry:` skill — so a deployment that followed the documented advice
# (`impi skill install --bundled`, then `impi skill assign`) is exactly the one
# that broke, and the error told the operator to install what they had installed.
#
# These go through the whole command rather than through the renderer, because
# the renderer was never the part that was wrong.


def _agent_with_library_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profiles = tmp_path / "profiles" / "agents" / "assistant"
    profiles.mkdir(parents=True)
    (profiles / "agent.yaml").write_text(
        "name: assistant\nrole: probe\nruntime:\n  tools: [read]\n"
        "  skills:\n    - registry:web-browsing\n"
    )
    (profiles / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    library = tmp_path / "skills"
    (library / "web-browsing").mkdir(parents=True)
    (library / "web-browsing" / "SKILL.md").write_text("---\nname: web-browsing\n---\n")
    monkeypatch.setenv("SKILLS_PATH", str(library))
    return library


def test_agent_list_resolves_a_library_skill(tmp_path, monkeypatch, _isolated_env, capsys):
    _agent_with_library_skill(tmp_path, monkeypatch)

    assert cli.main(["agent", "list"]) == 0
    assert "assistant" in capsys.readouterr().out


def test_agent_render_puts_the_library_path_into_the_compose_file(
    tmp_path, monkeypatch, _isolated_env
):
    library = _agent_with_library_skill(tmp_path, monkeypatch)
    conf = tmp_path / "conf"

    assert cli.main(["agent", "render", "--conf-dir", str(conf)]) == 0

    rendered = (conf / "agents.compose.yaml").read_text()
    assert "agent-assistant" in rendered
    # The skill has to have resolved to the library, since that is the directory
    # the agent's container mounts; a bare `registry:` name would reach the
    # runtime as something it cannot open.
    assert str(library) in rendered or "/app/skills" in rendered


def test_a_missing_library_skill_still_says_so(tmp_path, monkeypatch, _isolated_env, capsys):
    """The other half of the same message: wiring the library back must not hide
    a skill that genuinely is not installed."""
    profiles = tmp_path / "profiles" / "agents" / "assistant"
    profiles.mkdir(parents=True)
    (profiles / "agent.yaml").write_text(
        "name: assistant\nrole: probe\nruntime:\n  skills:\n    - registry:absent\n"
    )
    (profiles / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    monkeypatch.setenv("SKILLS_PATH", str(tmp_path / "skills"))

    assert cli.main(["agent", "list"]) == 2
    assert "unknown library skill 'absent'" in capsys.readouterr().err


def test_http_add_caller_registers_token_and_allowlist(capsys, _isolated_env):
    rc = cli.main(["http", "add-caller", "my-app", "--agents", "helper"])
    assert rc == 0
    content = _read_env(_isolated_env)
    assert "HTTP_CALLER_TOKEN__MY_APP=" in content
    assert "HTTP_CALLER_AGENTS__MY_APP=helper" in content
    out = capsys.readouterr().out
    assert "/v1" in out and "caller" in out
    assert cli.main(["http", "add-caller", "Bad Name"]) == 2


class _Pong:
    status_code = 200


def test_health_reports_the_receiver_secret(
    monkeypatch, _isolated_env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Health says whether the receiver has its secret, and what the slash
    command URL looks like once it does — the one thing an operator has to
    re-register."""
    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: _Pong())
    root = Path(_isolated_env).parent / "profiles" / "agents" / "alpha"
    root.mkdir(parents=True)
    (root / "agent.yaml").write_text("name: alpha\nrole: helper\n", encoding="utf-8")
    (root / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    # No agent runs (no token): no receiver is built, and no secret is owed —
    # what the engine itself decides, however GATEWAY reads.
    _isolated_env.write_text("GATEWAY=mattermost\n")
    assert cli.main(["health"]) == 0
    assert "INTEGRATIONS_SECRET" not in capsys.readouterr().err

    _isolated_env.write_text("GATEWAY=mattermost\nAGENTS_MM_TOKEN__ALPHA=a\n")
    assert cli.main(["health"]) == 1
    assert "INTEGRATIONS_SECRET" in capsys.readouterr().err

    _isolated_env.write_text(
        "GATEWAY=mattermost\nAGENTS_MM_TOKEN__ALPHA=a\nINTEGRATIONS_PUBLIC_URL=http://impi:8423\n"
        "INTEGRATIONS_SECRET=k2Xy8qLmN0pRsTuVwZ\n"
    )
    assert cli.main(["health"]) == 0
    captured = capsys.readouterr()
    assert "http://impi:8423/k2Xy8qLmN0pRsTuVwZ/command/<agent>" in captured.out


def test_health_warns_about_agents_sharing_the_engines_process(
    monkeypatch, _isolated_env, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: _Pong())
    root = Path(_isolated_env).parent / "profiles" / "agents"
    for name in ("alpha", "beta"):
        (root / name).mkdir(parents=True)
        (root / name / "agent.yaml").write_text(
            f"name: {name}\nrole: helper\nruntime:\n  tools: [bash]\n", encoding="utf-8"
        )
        (root / name / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    _isolated_env.write_text(
        "GATEWAY=mattermost\nINTEGRATIONS_SECRET=k2Xy8qLmN0pRsTuVwZ\n"
        "AGENTS_MM_TOKEN__ALPHA=a\nAGENTS_MM_TOKEN__BETA=b\nRUNTIME_CONFINEMENT=off\n"
    )
    assert cli.main(["health"]) == 0
    out = capsys.readouterr().out
    assert "agents alpha, beta run unconfined in the engine's own process space" in out


def test_health_says_how_each_agent_is_confined(
    monkeypatch, _isolated_env, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: _Pong())
    monkeypatch.setattr(cli, "landlock_abi", lambda: 7)
    root = Path(_isolated_env).parent / "profiles" / "agents"
    for name in ("alpha", "beta"):
        (root / name).mkdir(parents=True)
        (root / name / "agent.yaml").write_text(
            f"name: {name}\nrole: helper\nruntime:\n  tools: [bash]\n", encoding="utf-8"
        )
        (root / name / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    _isolated_env.write_text(
        "GATEWAY=mattermost\nINTEGRATIONS_SECRET=k2Xy8qLmN0pRsTuVwZ\n"
        "AGENTS_MM_TOKEN__ALPHA=a\nAGENTS_MM_TOKEN__BETA=b\nAGENTS_CONFINEMENT__BETA=off\n"
        "AGENTS_MM_TOKEN__SUPPORT=s\n"
    )
    assert cli.main(["health"]) == 0
    out = capsys.readouterr().out
    # support is part of the engine: unconfined unless its profile says otherwise
    assert "confinement: Landlock ABI 7; alpha=conversation; unconfined: beta, support" in out
    assert "agents beta run unconfined" in out  # alpha is confined: not a neighbour

    monkeypatch.setattr(cli, "landlock_abi", lambda: 0)
    assert cli.main(["health"]) == 0
    out = capsys.readouterr().out
    assert "this kernel has no Landlock" in out and "agents alpha, beta run unconfined" in out


def test_health_under_gvisor_fails_where_no_sandbox_starts_and_says_what_holds_where_one_does(
    monkeypatch, _isolated_env, capsys: pytest.CaptureFixture[str]
) -> None:
    from crucible.confinement import GVisor, MechanismUnavailable

    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: _Pong())
    root = Path(_isolated_env).parent / "profiles" / "agents" / "alpha"
    root.mkdir(parents=True)
    (root / "agent.yaml").write_text("name: alpha\nrole: helper\nruntime:\n  tools: [bash]\n", encoding="utf-8")
    (root / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    _isolated_env.write_text(
        "GATEWAY=mattermost\nINTEGRATIONS_SECRET=k2Xy8qLmN0pRsTuVwZ\nAGENTS_MM_TOKEN__ALPHA=a\n"
        "AGENTS_MM_TOKEN__SUPPORT=s\nRUNTIME_CONFINEMENT_MECHANISM=gvisor\n"
        f"RUNTIME_GVISOR_BIN={Path(_isolated_env).parent / 'no-runsc'}\n"
    )
    # No runsc at that path: nothing confined would start, and health fails —
    # with no line about a network no sandbox has.
    assert cli.main(["health"]) == 1
    said = capsys.readouterr()
    assert "cannot hold a process here" in said.err and "is not installed" in said.err
    assert "no confined agent's process the engine starts will start" in said.err
    assert "network: a sandboxed process" not in said.out + said.err

    def starts(self: GVisor) -> None:
        return None

    monkeypatch.setattr(GVisor, "check_available", starts)
    monkeypatch.setattr(GVisor, "described", lambda self: "gVisor release 20261228, network: sandbox")
    assert cli.main(["health"]) == 0
    out = capsys.readouterr().out
    assert "confinement: gVisor release 20261228, network: sandbox; alpha=conversation; unconfined: support" in out
    assert "network: a sandboxed process has a network of its own" in out

    def refuses(self: GVisor) -> None:
        raise MechanismUnavailable("a gVisor sandbox did not start: operation not permitted")

    monkeypatch.setattr(GVisor, "check_available", refuses)
    assert cli.main(["health"]) == 1
    assert "a gVisor sandbox did not start: operation not permitted" in capsys.readouterr().err


def test_health_lists_the_extensions_present_and_enabled(
    monkeypatch, _isolated_env, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: _Pong())
    root = Path(_isolated_env).parent / "profiles"
    (root / "agents").mkdir(parents=True)
    for name in ("jira", "planted"):
        (root / "_extensions" / name).mkdir(parents=True)
        (root / "_extensions" / name / "index.ts").write_text("// x", encoding="utf-8")
    _isolated_env.write_text(
        "GATEWAY=mattermost\nINTEGRATIONS_SECRET=k2Xy8qLmN0pRsTuVwZ\nRUNTIME_EXTENSIONS=jira\n"
    )
    assert cli.main(["health"]) == 0
    out = capsys.readouterr().out
    assert "jira, planted; enabled (RUNTIME_EXTENSIONS): jira" in out


def test_health_reports_a_bad_extension_name_instead_of_crashing(
    monkeypatch, _isolated_env, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: _Pong())
    (Path(_isolated_env).parent / "profiles" / "agents").mkdir(parents=True)
    _isolated_env.write_text(
        "GATEWAY=mattermost\nINTEGRATIONS_SECRET=k2Xy8qLmN0pRsTuVwZ\nRUNTIME_EXTENSIONS=../x\n"
    )
    assert cli.main(["health"]) == 1
    assert "RUNTIME_EXTENSIONS" in capsys.readouterr().err


def test_health_checks_the_receiver_secret_when_one_agent_is_on_mattermost(
    monkeypatch, _isolated_env, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: _Pong())
    root = Path(_isolated_env).parent / "profiles" / "agents" / "alpha"
    root.mkdir(parents=True)
    (root / "agent.yaml").write_text("name: alpha\nrole: r\n", encoding="utf-8")
    (root / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    _isolated_env.write_text(
        "GATEWAY=slack\nAGENTS_GATEWAY__ALPHA=mattermost\nAGENTS_MM_TOKEN__ALPHA=t\n"
    )
    assert cli.main(["health"]) == 1
    assert "INTEGRATIONS_SECRET" in capsys.readouterr().err


def test_health_names_each_agents_fallback_models_and_the_ones_with_no_login(
    monkeypatch, _isolated_env, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(cli.httpx, "get", lambda url, timeout: _Pong())
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir()
    (agent_dir / "auth.json").write_text('{"openai-codex": {"type": "oauth"}}')
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    root = Path(_isolated_env).parent / "profiles" / "agents"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "agent.yaml").write_text(
        "name: alpha\nrole: helper\nruntime:\n  fallback_models: [openai-codex/gpt-5.5, nowhere/model]\n",
        encoding="utf-8",
    )
    (root / "alpha" / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    _isolated_env.write_text(
        "GATEWAY=mattermost\nINTEGRATIONS_SECRET=k2Xy8qLmN0pRsTuVwZ\nAGENTS_MM_TOKEN__ALPHA=a\n"
    )
    assert cli.main(["health"]) == 0
    out = capsys.readouterr().out
    assert "fallback models: alpha: openai-codex/gpt-5.5 → nowhere/model" in out
    assert "alpha → nowhere/model" in out and "alpha → openai-codex" not in out

    # Defined in models.json: enough for an agent the engine runs, not for one
    # in its own container, which is handed the credential file alone.
    (agent_dir / "models.json").write_text('{"providers": {"nowhere": {"baseUrl": "http://x"}}}')
    assert cli.main(["health"]) == 0
    assert "alpha → nowhere/model" not in capsys.readouterr().out
    _isolated_env.write_text(
        "GATEWAY=mattermost\nINTEGRATIONS_SECRET=k2Xy8qLmN0pRsTuVwZ\nAGENTS_MM_TOKEN__ALPHA=a\n"
        "AGENT_HOSTS_ENABLED=true\nAGENTS_HOST_TOKEN__ALPHA=h\n"
    )
    assert cli.main(["health"]) == 0
    assert "alpha → nowhere/model" in capsys.readouterr().out


def test_agent_add_names_the_runtime_in_the_profile(tmp_path, _isolated_env):
    import yaml

    rc = cli.main([
        "agent", "add", "--name", "coder", "--role", "r", "--bot-token", "tok", "--runtime", "claude", "--yes",
    ])
    assert rc == 0
    data = yaml.safe_load((tmp_path / "profiles" / "agents" / "coder" / "agent.yaml").read_text())
    assert data["runtime"]["kind"] == "claude"


def test_runtime_login_runs_the_clis_login_for_a_claude_agent_and_refuses_for_pi(tmp_path, monkeypatch, _isolated_env, capsys):
    from crucible.runtimes.acp.testing import FAKE_CLAUDE_CLI, staged_claude_adapter

    root = staged_claude_adapter(tmp_path / "stage", monkeypatch, cli=FAKE_CLAUDE_CLI)
    monkeypatch.setenv("CLAUDE_ACP_BIN", str(root / ".bin" / "claude-agent-acp"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    assert cli.main(["agent", "add", "--name", "coder", "--role", "r", "--bot-token", "t", "--runtime", "claude", "--yes"]) == 0
    assert cli.main(["agent", "add", "--name", "plain", "--role", "r", "--bot-token", "t", "--yes"]) == 0
    ran: dict = {}

    def fake_exec(program, argv, env):
        ran.update(program=program, argv=argv, env=env)

    monkeypatch.setattr(cli.os, "execvpe", fake_exec)
    assert cli.main(["runtime", "login", "coder"]) is None or ran  # exec returns nothing; the fake did
    home = tmp_path / "data" / "homes" / "coder" / "claude"
    assert ran["argv"] == [str(root / "@anthropic-ai" / "claude-agent-sdk-linux-x64" / "claude"), "auth", "login"]
    assert ran["env"]["CLAUDE_CONFIG_DIR"] == str(home) and home.is_dir()
    assert f"the login is kept in {home}" in capsys.readouterr().out
    ran.clear()
    assert cli.main(["runtime", "login", "plain"]) == 2
    assert not ran and "plain runs on pi; pi signs in once for every agent, with /login" in capsys.readouterr().err
    assert cli.main(["runtime", "login", "nobody"]) == 2


def test_agent_add_on_codex_scaffolds_a_profile_codex_runs_and_login_runs_codexs(tmp_path, monkeypatch, _isolated_env, capsys):
    import yaml

    from crucible.runtimes.acp.testing import FAKE_CODEX_CLI, staged_codex_adapter

    root = staged_codex_adapter(tmp_path / "stage", monkeypatch, cli=FAKE_CODEX_CLI)
    monkeypatch.setenv("CODEX_ACP_BIN", str(root / ".bin" / "codex-acp"))
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr("sys.platform", "linux")
    assert cli.main(["agent", "add", "--name", "scribe", "--role", "r", "--bot-token", "t", "--runtime", "codex", "--yes"]) == 0
    data = yaml.safe_load((tmp_path / "profiles" / "agents" / "scribe" / "agent.yaml").read_text())
    assert data["runtime"]["kind"] == "codex" and data["runtime"]["system_prompt"] == "append"
    assert data["runtime"]["tools"] == ["write"]
    ran: dict = {}

    def fake_exec(program, argv, env):
        ran.update(program=program, argv=argv, env=env)

    monkeypatch.setattr(cli.os, "execvpe", fake_exec)
    assert cli.main(["runtime", "login", "scribe"]) is None or ran
    home = tmp_path / "data" / "homes" / "scribe" / "codex"
    assert ran["argv"] == [str(root / "@openai" / "codex" / "bin" / "codex.js"), "login", "--device-auth"]
    assert ran["env"]["CODEX_HOME"] == str(home) and home.is_dir()
    assert f"the login is kept in {home}" in capsys.readouterr().out


def test_store_migrate_moves_the_inventory_back_and_forward(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DOTENV_PATH", "/dev/null")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert cli.main(["store", "migrate"]) == 0
    assert "moved from revision base to 0003" in capsys.readouterr().out
    assert cli.main(["store", "migrate"]) == 0
    assert "at revision 0003; nothing to do" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert cli.main(["store", "migrate", "--to", "base"]) == 1  # back drops data: asked, and refused
    assert "cancelled" in capsys.readouterr().out
    assert cli.main(["store", "migrate", "--to", "base", "--yes"]) == 0
    assert "moved from revision 0003 to base" in capsys.readouterr().out
    with closing(sqlite3.connect(tmp_path / "impi.db")) as conn:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "sessions" not in tables


def test_store_migrate_names_the_revisions_it_knows(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DOTENV_PATH", "/dev/null")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert cli.main(["store", "migrate", "--to", "9999"]) == 1
    assert "no revision '9999': the revisions are 0001, 0002, 0003, or base" in capsys.readouterr().err


def test_store_migrate_on_mongo_says_it_has_no_revisions(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DOTENV_PATH", "/dev/null")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STORE_BACKEND", "mongo")
    monkeypatch.setenv("DB_URL", "mongodb://localhost:1/?serverSelectionTimeoutMS=100")
    assert cli.main(["store", "migrate"]) == 1
    assert "the mongo inventory has no schema revisions" in capsys.readouterr().err
