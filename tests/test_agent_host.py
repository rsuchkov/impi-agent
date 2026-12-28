"""The engine driving a runtime that lives in another container.

Two of these are contract tests. The host re-declares the wire rather than
importing it, and builds its own command line rather than being handed one, so
the only thing keeping the two sides honest is a test that puts them side by
side. If one of these fails, an agent would behave differently for having moved
— which is exactly what moving it must not do.
"""

import asyncio
import contextlib
import json
import logging
import os
import stat
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from crucible.runtimes.common.memory import safe_session_id
from crucible.runtimes.pi.errors import PiHostError
from crucible.runtimes.pi.hosts import wire as engine_wire
from crucible.runtimes.pi.hosts.local import (
    LocalHost,
    _environment,
    command_args,
    interactive_args,
)
from crucible.runtimes.pi.hosts.remote import RemoteHost, RemoteTransport
from crucible.runtimes.pi.spawn import SpawnRequest
from runtime_relay import wire as host_wire
from runtime_relay.config import HostConfig
from runtime_relay.server import RelayServer
from runtime_relay.spawn import SpawnRejected
from runtime_relay.spawn import command_args as host_command_args
from runtime_relay.spawn import parse as host_parse
from tests.conftest import free_port, serve_app


def _constants(module: object) -> dict[str, object]:
    return {
        name: value
        for name, value in vars(module).items()
        if name.isupper() and not name.startswith("_")
    }


def test_the_two_wire_declarations_agree() -> None:
    assert _constants(engine_wire) == _constants(host_wire)


# --- the same command line, wherever the agent runs ---------------------------


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    profile = tmp_path / "agents" / "assistant"
    (profile / "skills" / "own").mkdir(parents=True, exist_ok=True)
    library = tmp_path / "skills"
    (library / "web-browsing").mkdir(parents=True, exist_ok=True)
    return profile, library


def _request(profile: Path, library: Path, **overrides: object) -> SpawnRequest:
    base: dict[str, object] = {
        "agent": "assistant",
        "profile_dir": profile,
        "session_id": safe_session_id("assistant--chan/1"),
        "tools": ("read", "bash", "send_file"),
        "skills": (
            str(profile / "skills" / "own"),
            str(library / "web-browsing"),
        ),
        "provider": "openai-codex",
        "model": "gpt-5.5",
        "append_system_prompt": "Answer in mrkdwn.",
        "env": {"TOOL_URL": "http://impi:8422", "TOOL_TOKEN": "t0ken"},
    }
    base.update(overrides)
    return SpawnRequest(**base)  # type: ignore[arg-type]


def _host_config(tmp_path: Path, profile: Path, library: Path, **over: object) -> HostConfig:
    settings: dict[str, object] = {
        "agent": "assistant",
        "token": "shared",
        "profile_dir": profile.resolve(),
        "library_dir": library.resolve(),
        "session_dir": tmp_path / "sessions",
        "work_dir": tmp_path / "work",
        "runtime_bin": "pi",
        "extensions": (tmp_path / "bridge" / "index.ts",),
    }
    settings.update(over)
    return HostConfig(**settings)  # type: ignore[arg-type]


def test_the_command_line_is_the_same_wherever_the_agent_runs(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    sessions = tmp_path / "sessions"
    request = _request(
        profile,
        library,
        session_dir=tmp_path / "pi-sessions",
        extensions=(str(tmp_path / "bridge" / "index.ts"),),
        thinking="high",
    )
    local = command_args(request, session_dir=sessions)
    assert local[local.index("--thinking") + 1] == "high"

    payload = RemoteHost(url="http://x", token="t", library_root=library)._spawn_payload(
        request
    )
    config = _host_config(tmp_path, profile, library)
    remote = host_command_args(host_parse(payload, config), config=config, session_dir=sessions)

    assert local == remote
    # And it really is the whole command line, not two empty lists agreeing.
    assert "--tools" in local and "--skill" in local


def test_a_terminal_gets_the_same_profile_without_the_engine(tmp_path: Path) -> None:
    """`impi escape` starts the agent's pi for a person. What the PROFILE says —
    tools, skills, model, the system-prompt suffix — must be exactly what the
    engine would say, or an agent would behave differently for being watched;
    what the engine adds for itself (RPC mode, its session, its tool bridge) is
    all that goes."""
    profile, library = _dirs(tmp_path)
    sessions = tmp_path / "sessions"
    request = _request(profile, library, extensions=(str(tmp_path / "bridge" / "index.ts"),))
    rpc = command_args(request, session_dir=sessions)
    terminal = interactive_args(request, session_dir=sessions)

    stripped = list(rpc)
    for flag, value in (("--mode", "rpc"), ("--session-id", request.session_id),
                        ("-e", str(tmp_path / "bridge" / "index.ts"))):
        at = stripped.index(flag)
        assert stripped[at + 1] == value
        del stripped[at:at + 2]
    assert terminal == stripped
    assert "--approve" in terminal and "--tools" in terminal and "--skill" in terminal
    # The allowlist is the only gate for a person too: no MCP server joins in.
    assert "--no-mcp" in rpc and "--no-mcp" in terminal


def test_a_skill_outside_the_mounted_roots_is_refused(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    stray = tmp_path / "elsewhere" / "skill"
    stray.mkdir(parents=True)
    request = _request(profile, library, skills=(str(stray),))

    host = RemoteHost(url="http://x", token="t", library_root=library)
    with pytest.raises(PiHostError, match="neither in its own profile"):
        host._spawn_payload(request)


def test_a_skill_reference_cannot_climb_out_of_its_root(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    config = _host_config(tmp_path, profile, library)
    payload = {
        engine_wire.KEY_VERSION: engine_wire.PROTOCOL_VERSION,
        engine_wire.KEY_AGENT: "assistant",
        engine_wire.KEY_SKILLS: [
            {engine_wire.KEY_ROOT: engine_wire.ROOT_PROFILE, engine_wire.KEY_PATH: "../../etc"}
        ],
    }
    with pytest.raises(SpawnRejected, match="outside"):
        host_parse(payload, config)


def test_a_request_for_another_agent_is_refused(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    config = _host_config(tmp_path, profile, library)
    payload = {
        engine_wire.KEY_VERSION: engine_wire.PROTOCOL_VERSION,
        engine_wire.KEY_AGENT: "somebody-else",
    }
    with pytest.raises(SpawnRejected, match="serves 'assistant'"):
        host_parse(payload, config)


def test_a_newer_protocol_is_refused_rather_than_half_understood(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    config = _host_config(tmp_path, profile, library)
    payload = {
        engine_wire.KEY_VERSION: engine_wire.PROTOCOL_VERSION + 1,
        engine_wire.KEY_AGENT: "assistant",
    }
    with pytest.raises(SpawnRejected, match="protocol"):
        host_parse(payload, config)


def test_a_file_an_env_variable_points_at_travels_as_content(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    manifest = tmp_path / "manifests" / "assistant.json"
    manifest.parent.mkdir()
    manifest.write_text('{"tools": []}', encoding="utf-8")
    request = _request(profile, library, env_files={"TOOL_MANIFEST": manifest})

    payload = RemoteHost(url="http://x", token="t", library_root=library)._spawn_payload(
        request
    )

    # The content crosses, never the path: the engine's path does not exist there.
    assert payload[engine_wire.KEY_ENV_FILES] == {"TOOL_MANIFEST": '{"tools": []}'}
    assert str(manifest) not in json.dumps(payload)


def test_the_local_host_still_passes_the_path_itself(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    manifest = tmp_path / "assistant.json"
    manifest.write_text("{}", encoding="utf-8")
    request = _request(profile, library, env_files={"TOOL_MANIFEST": manifest})

    # Same process, same filesystem: nothing to ship, and nothing changes.
    env = _environment(request)
    assert env is not None and env["TOOL_MANIFEST"] == str(manifest)


# --- end to end, over a real socket -------------------------------------------


FAKE_RUNTIME = """#!/usr/bin/env python3
import sys
sys.stderr.write("fake runtime up\\n")
sys.stderr.flush()
for line in sys.stdin:
    line = line.strip()
    if line == "quit":
        sys.stderr.write("asked to quit\\n")
        raise SystemExit(3)
    sys.stdout.write('{"echo": %s}\\n' % line)
    sys.stdout.flush()
"""


class _Rig:
    def __init__(self, runner: web.AppRunner, port: int) -> None:
        self.runner = runner
        self.port = port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def stop(self) -> None:
        await self.runner.cleanup()


async def _serve(tmp_path: Path, **over: object) -> _Rig:
    profile, library = _dirs(tmp_path)
    runtime = tmp_path / "fake-runtime"
    runtime.write_text(FAKE_RUNTIME, encoding="utf-8")
    runtime.chmod(runtime.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    settings: dict[str, object] = {"runtime_bin": str(runtime), "extensions": ()}
    settings.update(over)
    config = _host_config(tmp_path, profile, library, **settings)
    runner, port = await serve_app(RelayServer(config).app())
    return _Rig(runner, port)


async def test_the_relay_says_the_port_it_was_given(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    profile, library = _dirs(tmp_path)
    server = RelayServer(_host_config(tmp_path, profile, library, host="127.0.0.1", port=0))
    assert server.port == 0
    with caplog.at_level(logging.INFO, logger="runtime_relay.server"):
        serving = asyncio.create_task(server.run())
        try:
            async with asyncio.timeout(5):
                while "listening on" not in caplog.text:
                    await asyncio.sleep(0.01)
            assert server.port > 0
            assert f"listening on 127.0.0.1:{server.port} " in caplog.text  # the port it got, not 0
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{server.port}{host_wire.HEALTH_PATH}") as resp:
                    assert resp.status == 200
        finally:
            serving.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await serving
    assert server.port == 0  # stopped: the configured one again


async def test_a_turn_crosses_the_wire_and_comes_back(tmp_path: Path) -> None:
    rig = await _serve(tmp_path)
    profile, library = _dirs(tmp_path)
    host = RemoteHost(url=rig.url, token="shared", library_root=library)
    try:
        transport = await host.open(_request(profile, library, skills=()))
        assert isinstance(transport, RemoteTransport)
        lines = transport.lines()
        await transport.send('"hello"\n')
        assert json.loads(await anext(lines)) == {"echo": "hello"}

        await transport.send("quit\n")
        rest = [line async for line in lines]
        assert rest == []
        # The runtime's own stderr comes back with the exit, which is what turns
        # "it died" into something an operator can act on.
        detail = await transport.exit_detail()
        assert "exit code 3" in detail and "asked to quit" in detail
    finally:
        await host.aclose()
        await rig.stop()


async def test_only_the_granted_environment_goes_on_the_wire() -> None:
    """The engine used to hand a runtime its whole environment. Across a
    container boundary that would be the engine's entire secret set, so the
    request carries what was granted and nothing else."""
    profile = Path("/agents/assistant")
    request = SpawnRequest(
        agent="assistant",
        profile_dir=profile,
        env={"TOOL_TOKEN": "t0ken"},
    )

    payload = RemoteHost(url="http://x", token="t")._spawn_payload(request)

    assert payload[engine_wire.KEY_ENV] == {"TOOL_TOKEN": "t0ken"}
    assert "PATH" not in payload[engine_wire.KEY_ENV]  # type: ignore[operator]


async def test_the_granted_environment_reaches_the_process(tmp_path: Path) -> None:
    reporter = tmp_path / "reporter"
    reporter.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "sys.stdout.write(json.dumps({'granted': os.environ.get('TOOL_TOKEN')}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "import time; time.sleep(30)\n",
        encoding="utf-8",
    )
    reporter.chmod(reporter.stat().st_mode | stat.S_IEXEC)
    rig = await _serve(tmp_path, runtime_bin=str(reporter))
    profile, library = _dirs(tmp_path)
    host = RemoteHost(url=rig.url, token="shared", library_root=library)
    try:
        transport = await host.open(_request(profile, library, skills=()))
        reported = json.loads(await anext(transport.lines()))
        assert reported["granted"] == "t0ken"
    finally:
        await host.aclose()
        await rig.stop()


async def test_a_wrong_token_is_refused_before_anything_starts(tmp_path: Path) -> None:
    rig = await _serve(tmp_path)
    profile, library = _dirs(tmp_path)
    host = RemoteHost(url=rig.url, token="wrong", library_root=library)
    try:
        with pytest.raises(PiHostError, match="refused the connection"):
            await host.open(_request(profile, library, skills=()))
    finally:
        await host.aclose()
        await rig.stop()


async def test_a_host_that_is_not_there_says_so(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    host = RemoteHost(
        url=f"http://127.0.0.1:{free_port()}", token="shared", library_root=library
    )
    try:
        with pytest.raises(PiHostError, match="not reachable"):
            await host.open(_request(profile, library, skills=()))
    finally:
        await host.aclose()


async def test_a_host_serving_another_agent_refuses_the_spawn(tmp_path: Path) -> None:
    rig = await _serve(tmp_path, agent="developer")
    profile, library = _dirs(tmp_path)
    host = RemoteHost(url=rig.url, token="shared", library_root=library)
    try:
        with pytest.raises(PiHostError, match="refused the spawn"):
            await host.open(_request(profile, library, skills=()))
    finally:
        await host.aclose()
        await rig.stop()


async def test_health_answers_without_a_token(tmp_path: Path) -> None:
    rig = await _serve(tmp_path)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(rig.url + host_wire.HEALTH_PATH) as response:
                body = await response.json()
        assert body[host_wire.KEY_AGENT] == "assistant"
        assert body[host_wire.KEY_VERSION] == host_wire.PROTOCOL_VERSION
    finally:
        await rig.stop()


async def test_closing_the_session_stops_the_process(tmp_path: Path) -> None:
    rig = await _serve(tmp_path)
    profile, library = _dirs(tmp_path)
    host = RemoteHost(url=rig.url, token="shared", library_root=library)
    try:
        transport = await host.open(_request(profile, library, skills=()))
        await transport.send('"one"\n')
        assert json.loads(await anext(transport.lines())) == {"echo": "one"}
        await transport.aclose()
        # The socket really is gone rather than half-open: a send fails at once.
        with pytest.raises(BrokenPipeError):
            await transport.send('"two"\n')
    finally:
        await host.aclose()
        await rig.stop()


# --- what a child process inherits ------------------------------------------------


def test_the_engines_secrets_stay_out_of_the_child(tmp_path: Path, monkeypatch) -> None:
    """A child gets the base set and what it was granted; a token the engine
    happens to hold is not among them."""
    profile, library = _dirs(tmp_path)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "/elsewhere")
    monkeypatch.setenv("AGENTS_MM_TOKEN__ASSISTANT", "chat-token")
    monkeypatch.setenv("HTTP_CALLER_TOKEN__PORTAL", "caller-token")
    env = _environment(_request(profile, library))
    assert env["PATH"] == "/usr/bin" and env["LC_ALL"] == "C.UTF-8"
    assert env["HTTPS_PROXY"] == "http://proxy:3128"
    assert env["PI_CODING_AGENT_DIR"] == "/elsewhere"
    assert env["TOOL_TOKEN"] == "t0ken"  # granted
    assert "AGENTS_MM_TOKEN__ASSISTANT" not in env
    assert "HTTP_CALLER_TOKEN__PORTAL" not in env


def test_a_name_the_request_inherits_is_handed_over_globs_included(tmp_path: Path, monkeypatch) -> None:
    profile, library = _dirs(tmp_path)
    monkeypatch.setenv("BROWSER_CDP_URL", "http://browser:9222")
    monkeypatch.setenv("SECRET_BROKER_URL", "https://ward:8425")
    monkeypatch.setenv("SECRET_BROKER_CERTS_DIR", "/certs")
    monkeypatch.setenv("SECRET_OTHER", "no")
    env = _environment(_request(profile, library, inherit=("BROWSER_CDP_URL", "SECRET_BROKER_*")))
    assert env["BROWSER_CDP_URL"] == "http://browser:9222"
    assert env["SECRET_BROKER_URL"] == "https://ward:8425"
    assert env["SECRET_BROKER_CERTS_DIR"] == "/certs"
    assert "SECRET_OTHER" not in env


def test_a_process_that_is_part_of_the_engine_inherits_everything(tmp_path: Path, monkeypatch) -> None:
    profile, library = _dirs(tmp_path)
    monkeypatch.setenv("AGENTS_MM_TOKEN__ASSISTANT", "chat-token")
    env = _environment(_request(profile, library, inherit_all=True))
    assert env["AGENTS_MM_TOKEN__ASSISTANT"] == "chat-token"
    assert env["TOOL_TOKEN"] == "t0ken"


def test_what_the_engine_shipped_is_written_for_this_user_alone(tmp_path: Path) -> None:
    """The manifest of an agent's tools, in a scratch directory and a file only
    the runtime's user can read — whatever the umask of the host process."""
    import os

    from runtime_relay.spawn import Spawn

    profile, library = _dirs(tmp_path)
    server = RelayServer(_host_config(tmp_path, profile, library))
    scratch = tmp_path / "work" / "session-x"
    previous = os.umask(0o022)
    try:
        env = server._environment(Spawn(env_files={"TOOL_MANIFEST": "{}"}), scratch)
    finally:
        os.umask(previous)
    written = Path(env["TOOL_MANIFEST"])
    assert written.read_text() == "{}"
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert stat.S_IMODE(scratch.stat().st_mode) == 0o700


def test_the_host_loads_only_the_extensions_it_was_named(tmp_path: Path, caplog) -> None:
    """A mounted directory alone loads nothing; the names do."""
    from runtime_relay.config import (
        ENV_EXTENSION_NAMES,
        ENV_EXTENSIONS_DIR,
        _extensions,
    )

    root = tmp_path / "_extensions"
    for name in ("jira", "planted"):
        (root / name).mkdir(parents=True)
        (root / name / "index.ts").write_text("// x", encoding="utf-8")
    assert _extensions({ENV_EXTENSIONS_DIR: str(root)}) == ()
    loaded = _extensions({ENV_EXTENSIONS_DIR: str(root), ENV_EXTENSION_NAMES: "jira, ghost"})
    assert loaded == (root / "jira" / "index.ts",)
    assert "extension ghost is named but" in caplog.text  # said, not silently dropped
    with pytest.raises(Exception, match="not an extension name"):
        _extensions({ENV_EXTENSIONS_DIR: str(root), ENV_EXTENSION_NAMES: "../x"})


# --- confinement ----------------------------------------------------------------


def _scoped(profile: Path, library: Path, tmp_path: Path, **over: object) -> SpawnRequest:
    from crucible.confinement import ProcessScope

    scope = ProcessScope(readable=(tmp_path / "skills",), writable=(tmp_path / "files",),
                         env={"TMPDIR": str(tmp_path / "t"), "HOME": str(tmp_path / "h")})
    return _request(profile, library, process_scope=scope, **over)


def test_the_runtime_adds_what_it_needs_to_the_applications_scope(tmp_path: Path, monkeypatch) -> None:
    from crucible.runtimes.pi.hosts.local import runtime_process_scope

    profile, library = _dirs(tmp_path)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pihome"))
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    plain_manifest = tmp_path / "plain.json"
    plain_manifest.write_text("{}")
    request = _scoped(profile, library, tmp_path, env_files={"TOOL_MANIFEST": manifest},
                      env={"OTHER_MANIFEST": str(plain_manifest), "TOOL_TOKEN": "t"})
    scope = runtime_process_scope(request, tmp_path / "sessions" / "assistant", program="pi")
    assert tmp_path / "skills" in scope.readable and tmp_path / "files" in scope.writable  # the application's
    assert Path("/usr") in scope.readable and profile in scope.readable
    assert manifest in scope.readable and plain_manifest in scope.readable
    assert tmp_path / "sessions" / "assistant" in scope.writable  # its memory
    # The credential is read, never written: rewritten, it could carry a command
    # every other runtime process would run.
    assert tmp_path / "pihome" in scope.readable
    assert not any(str(p).startswith(str(tmp_path / "pihome")) for p in (*scope.writable, *scope.writable_files))
    assert tmp_path / "pihome" in scope.mkdir_only  # a lock, no planted file
    assert tmp_path / "pihome" not in scope.writable


def test_the_runtime_adds_the_ports_of_the_services_the_environment_points_at(tmp_path: Path, monkeypatch) -> None:
    """The tool server the bridge calls, a browser, a broker, a proxy: each a
    URL in the environment the process is started with — what the engine
    grants it and what it inherits — and each a service it was meant to
    reach, as a file it is pointed at is one it was meant to read."""
    from crucible.confinement import ProcessScope
    from crucible.runtimes.pi.hosts.local import runtime_process_scope

    profile, library = _dirs(tmp_path)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pihome"))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")  # inherited always
    monkeypatch.setenv("BROWSER_CDP_URL", "http://browser:9222")  # inherited when the request names it
    monkeypatch.setenv("NOT_FOR_THE_PROCESS", "http://elsewhere:9999")
    restricted = ProcessScope(tcp_ports=(443, 80))
    request = _request(
        profile, library, process_scope=restricted, inherit=("BROWSER_CDP_URL",),
        env={"TOOL_URL": "http://127.0.0.1:8422", "TOOL_TOKEN": "t", "OTHER": "not a url", "PATH_LIKE": "/http://x"},
    )
    assert set(runtime_process_scope(request, None, program="pi").tcp_ports) == {443, 80, 8422, 3128, 9222}
    # The host hands the environment it computed, so the two agree; a URL on
    # its scheme's port adds nothing new, and the port is named once.
    again = _request(profile, library, process_scope=restricted, env={"TOOL_URL": "https://tools.internal", "TOOL_TOKEN": "t"})
    scope = runtime_process_scope(again, None, program="pi", env={"TOOL_URL": "https://tools.internal"})
    assert scope.tcp_ports == (443, 80)
    # Not restricted: nothing to add — a port alone would be a restriction.
    open_request = _request(profile, library, process_scope=ProcessScope(), env={"TOOL_URL": "http://127.0.0.1:8422"})
    assert runtime_process_scope(open_request, None, program="pi").tcp_ports == ()


async def test_a_scoped_request_starts_the_runtime_through_the_launcher(tmp_path: Path, monkeypatch) -> None:
    from crucible.confinement import LAUNCHER_PATH

    profile, library = _dirs(tmp_path)
    started: list[tuple[str, list[str], dict]] = []

    async def spawn(program, args, *, cwd, env):
        started.append((program, list(args), env))

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", spawn)
    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.landlock_abi", lambda: 7)
    await LocalHost().open(_scoped(profile, library, tmp_path))
    program, args, env = started[0]
    assert str(LAUNCHER_PATH) in args and args[args.index("--") + 1] == "pi"
    assert "PI_CODING_AGENT_DIR" in env and env["TMPDIR"] == str(tmp_path / "t")


async def test_without_landlock_a_scoped_request_starts_the_runtime_as_it_is(tmp_path: Path, monkeypatch, caplog) -> None:
    profile, library = _dirs(tmp_path)
    started: list[str] = []
    envs: list[dict] = []

    async def spawn(program, args, *, cwd, env):
        started.append(program)
        envs.append(env)

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", spawn)
    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.landlock_abi", lambda: 0)
    with caplog.at_level("WARNING"):
        await LocalHost().open(_scoped(profile, library, tmp_path))
    assert started == ["pi"]
    assert "no Landlock" in caplog.text
    # Its own HOME still, and still the account it logs in with.
    assert envs[0]["HOME"] == str(tmp_path / "h") and "PI_CODING_AGENT_DIR" in envs[0]


# --- confinement across the wire -----------------------------------------------


def _confined_request(profile: Path, library: Path, files: Path, **over: object) -> SpawnRequest:
    from crucible.confinement import ProcessScope

    own = files / "dm1"
    scope = ProcessScope(
        writable=(Path("/engine/scratch/tmp"), own, Path("/srv/declared")),
        env={"TMPDIR": "/engine/scratch/tmp", "AGENT_FILES_DIR": str(own)},
    )
    return _request(profile, library, process_scope=scope, **over)


def test_the_scope_crosses_the_wire_as_names_the_host_resolves(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    files = tmp_path / "files" / "assistant"
    host = RemoteHost(url="http://x", token="t", library_root=library, files_root=files)

    payload = host._spawn_payload(_confined_request(profile, library, files))
    # This side's scratch and declared paths mean nothing over there: left out.
    assert payload[engine_wire.KEY_CONFINEMENT] == {
        engine_wire.KEY_WRITABLE: [{"root": "files", "path": "dm1", "variable": "AGENT_FILES_DIR"}]
    }
    assert "TMPDIR" not in payload[engine_wire.KEY_ENV]  # type: ignore[operator]
    # An unconfined spawn says nothing about confinement at all.
    assert engine_wire.KEY_CONFINEMENT not in host._spawn_payload(_request(profile, library))

    host_files = tmp_path / "host-files"
    config = _host_config(tmp_path, profile, library, files_dir=host_files.resolve())
    confinement = host_parse(payload, config).confinement
    assert confinement is not None
    assert confinement.writable == (host_files.resolve() / "dm1",)
    assert confinement.variables == {"AGENT_FILES_DIR": host_files.resolve() / "dm1"}
    assert confinement.tcp_ports == ()  # no port named: the network is not restricted over there either


def test_a_shared_directory_crosses_the_wire_under_its_own_root_and_is_named_on_the_host(tmp_path: Path) -> None:
    """A path under the engine's shared root is a `shared` reference; the host
    resolves it under its own shared mount and points the process at it by
    the variable the reference carries. A host with no shared mount refuses."""
    from crucible.confinement import ProcessScope

    profile, library = _dirs(tmp_path)
    shared = tmp_path / "shared"
    (shared / "crm-code").mkdir(parents=True)
    host = RemoteHost(url="http://x", token="t", library_root=library, files_root=tmp_path / "files", shared_root=shared)
    scope = ProcessScope(writable=(shared / "crm-code", Path("/srv/declared")), env={"AGENT_SHARED_DIR__CRM_CODE": str(shared / "crm-code")})
    payload = host._spawn_payload(_request(profile, library, process_scope=scope))
    assert payload[engine_wire.KEY_CONFINEMENT] == {
        engine_wire.KEY_WRITABLE: [{"root": "shared", "path": "crm-code", "variable": "AGENT_SHARED_DIR__CRM_CODE"}]
    }
    host_shared = tmp_path / "host-shared"
    config = _host_config(tmp_path, profile, library, shared_dir=host_shared.resolve())
    confinement = host_parse(payload, config).confinement
    assert confinement is not None
    assert confinement.writable == (host_shared.resolve() / "crm-code",)
    assert confinement.variables == {"AGENT_SHARED_DIR__CRM_CODE": host_shared.resolve() / "crm-code"}
    with pytest.raises(SpawnRejected, match="no shared directory mounted"):
        host_parse(payload, _host_config(tmp_path, profile, library))
    payload[engine_wire.KEY_CONFINEMENT] = {engine_wire.KEY_WRITABLE: [{"root": "shared", "path": "../other"}]}
    with pytest.raises(SpawnRejected, match="outside the shared directory"):
        host_parse(payload, config)


def test_the_ports_cross_the_wire_as_they_are(tmp_path: Path) -> None:
    from crucible.confinement import ProcessScope

    profile, library = _dirs(tmp_path)
    host = RemoteHost(url="http://x", token="t", library_root=library, files_root=tmp_path / "files")
    request = _request(profile, library, process_scope=ProcessScope(tcp_ports=(443, 80)))
    payload = host._spawn_payload(request)
    assert payload[engine_wire.KEY_CONFINEMENT] == {engine_wire.KEY_WRITABLE: [], engine_wire.KEY_PORTS: [443, 80]}
    config = _host_config(tmp_path, profile, library)
    assert host_parse(payload, config).confinement.tcp_ports == (443, 80)  # type: ignore[union-attr]
    for bad in (["https"], [0], [65536], [True]):
        payload[engine_wire.KEY_CONFINEMENT] = {engine_wire.KEY_WRITABLE: [], engine_wire.KEY_PORTS: bad}
        with pytest.raises(SpawnRejected, match="is not a TCP port"):
            host_parse(payload, config)


@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        ({"root": "files", "path": "../other-agent"}, "outside the files directory"),
        ({"root": "profile", "path": "."}, "only its files"),
        ({"root": "files", "path": "dm1", "variable": "NOT A NAME"}, "not an environment variable name"),
        ({"root": "files"}, "must carry a path"),
    ],
)
def test_a_confinement_the_host_cannot_honour_is_refused(tmp_path: Path, ref: dict, reason: str) -> None:
    profile, library = _dirs(tmp_path)
    config = _host_config(tmp_path, profile, library, files_dir=(tmp_path / "files").resolve())
    payload = RemoteHost(url="http://x", token="t")._spawn_payload(_request(profile, library, skills=()))
    payload[engine_wire.KEY_CONFINEMENT] = {engine_wire.KEY_WRITABLE: [ref]}
    with pytest.raises(SpawnRejected, match=reason):
        host_parse(payload, config)
    without_files = _host_config(tmp_path, profile, library)
    payload[engine_wire.KEY_CONFINEMENT] = {engine_wire.KEY_WRITABLE: [{"root": "files", "path": "dm1"}]}
    with pytest.raises(SpawnRejected, match="no files directory"):
        host_parse(payload, without_files)


def test_the_host_keeps_memory_in_a_directory_per_conversation(tmp_path: Path) -> None:
    from runtime_relay.spawn import migrate_session_layout

    root = tmp_path / "sessions"
    root.mkdir()
    for name in ("2026-10-03T10-00-00-000Z_assistant--c1.jsonl", "2026-10-04T10-00-00-000Z_assistant--c1.jsonl",
                 "2026-10-03T10-00-00-000Z_assistant--c2.jsonl", "notes"):
        (root / name).write_text("{}\n")
    assert migrate_session_layout(root) == 2
    assert len(list((root / "assistant--c1").iterdir())) == 2
    assert stat.S_IMODE((root / "assistant--c2").stat().st_mode) == 0o700
    assert (root / "notes").is_file()
    assert migrate_session_layout(root) == 0


REPORTER = """#!/bin/sh
printf '{"tmp": "%s", "home": "%s", "files": "%s", "token": "%s", "args": "%s"}\\n' \
    "$TMPDIR" "$HOME" "$AGENT_FILES_DIR" "$RUNTIME_RELAY_TOKEN" "$*"
for probe in "ls @PEER@" "cat /proc/@RELAY@/environ" "touch $AGENT_FILES_DIR/ok" "touch @FILES@/elsewhere"; do
    if sh -c "$probe" >/dev/null 2>&1; then r=allowed; else r=denied; fi
    printf '{"probe": "%s", "result": "%s"}\\n' "$probe" "$r"
done
exec sleep 30
"""


def _reporter(tmp_path: Path, peer: Path, files: Path) -> Path:
    # Its own directory: the host lets a process read where its program is
    # installed, and that must not be the whole test tree.
    script = tmp_path / "opt" / "reporter" / "reporter.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    text = REPORTER.replace("@PEER@", str(peer)).replace("@RELAY@", str(os.getpid())).replace("@FILES@", str(files))
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)
    return script


async def test_the_host_starts_a_confined_process_in_its_conversations_paths(tmp_path: Path, monkeypatch) -> None:
    from crucible.confinement import LAUNCHER_PATH, landlock_abi

    monkeypatch.setenv("RUNTIME_RELAY_TOKEN", "host-secret")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pihome"))
    profile, library = _dirs(tmp_path)
    sessions, files = tmp_path / "sessions", (tmp_path / "files").resolve()
    peer = sessions / "assistant--peer"
    peer.mkdir(parents=True)
    (peer / "2026-01-01_assistant--peer.jsonl").write_text("{}")
    rig = await _serve(tmp_path, runtime_bin=str(_reporter(tmp_path, peer, files)),
                       files_dir=files, launcher=LAUNCHER_PATH)
    host = RemoteHost(url=rig.url, token="shared", library_root=library, files_root=files)
    try:
        transport = await host.open(_confined_request(profile, library, files, skills=()))
        lines = transport.lines()
        started = json.loads(await anext(lines))
        # Memory of another conversation, the host's environment, its own
        # files, the agent's files outside its conversation.
        results = [json.loads(await anext(lines))["result"] for _ in range(4)]
    finally:
        await host.aclose()
        await rig.stop()
    assert started["token"] == ""  # the host's own variables stay its own
    assert started["files"] == str(files / "dm1")
    assert started["tmp"].startswith(str(tmp_path / "work")) and started["home"].endswith("home")
    own_memory = sessions.resolve() / safe_session_id("assistant--chan/1")
    assert f"--session-dir {own_memory}" in started["args"] and own_memory.is_dir()
    if not landlock_abi():
        pytest.skip("this kernel has no Landlock: the process ran unconfined")
    assert results == ["denied", "denied", "allowed", "denied"]


async def test_a_host_without_its_launcher_refuses_a_confined_spawn(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    files = (tmp_path / "files").resolve()
    rig = await _serve(tmp_path, files_dir=files, launcher=tmp_path / "missing.py")
    host = RemoteHost(url=rig.url, token="shared", library_root=library, files_root=files)
    try:
        with pytest.raises(PiHostError, match="launcher .* is missing"):
            await host.open(_confined_request(profile, library, files, skills=()))
    finally:
        await host.aclose()
        await rig.stop()


async def test_the_hosts_own_variables_stay_out_of_an_unconfined_process(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RUNTIME_RELAY_TOKEN", "host-secret")
    profile, library = _dirs(tmp_path)
    rig = await _serve(tmp_path, runtime_bin=str(_reporter(tmp_path, tmp_path, tmp_path)))
    host = RemoteHost(url=rig.url, token="shared", library_root=library)
    try:
        transport = await host.open(_request(profile, library, skills=(), session_id=None))
        started = json.loads(await anext(transport.lines()))
    finally:
        await host.aclose()
        await rig.stop()
    assert started["token"] == ""
    assert "--no-session" in started["args"] and "--session-dir" not in started["args"]


# --- the host's own rules, held to the engine's ---------------------------------


def test_the_host_confines_a_process_to_the_same_system_paths_as_the_engine() -> None:
    """Two copies of one security rule — the host may not import the library —
    held equal here, so one side cannot quietly grant more than the other."""
    from crucible.confinement import launcher
    from crucible.runtimes.common import scope
    from runtime_relay import confinement as relay

    assert relay.SYSTEM_READABLE == scope.SYSTEM_READABLE
    assert relay.DEVICE_WRITABLE == scope.DEVICE_WRITABLE
    assert relay.install_roots("pi") == scope.install_roots("pi")
    options = (relay.READABLE, relay.WRITABLE, relay.WRITABLE_FILE, relay.MKDIR_ONLY)
    assert options == (launcher.READABLE, launcher.WRITABLE, launcher.WRITABLE_FILE, launcher.MKDIR_ONLY)


def test_the_host_asks_the_launcher_whether_the_kernel_can_confine(tmp_path: Path, caplog) -> None:
    from crucible.confinement import LAUNCHER_PATH, landlock_abi
    from runtime_relay.confinement import landlock_abi as relay_abi
    from runtime_relay.confinement import log_confinement

    assert relay_abi(LAUNCHER_PATH) == landlock_abi()
    assert relay_abi(tmp_path / "missing.py") is None
    broken = tmp_path / "broken.py"
    broken.write_text("raise RuntimeError('no')\n")
    with caplog.at_level("INFO"):
        assert relay_abi(broken) is None  # said, and the host still starts
        log_confinement(tmp_path / "missing.py")
    assert "no working launcher" in caplog.text


async def test_a_planted_credential_stops_the_host_starting_a_runtime(tmp_path: Path, monkeypatch) -> None:
    agent_dir = tmp_path / "pihome"
    agent_dir.mkdir()
    (agent_dir / "auth.json").write_text(json.dumps({"openai": {"type": "api_key", "key": "!id"}}))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    rig = await _serve(tmp_path)
    profile, library = _dirs(tmp_path)
    host = RemoteHost(url=rig.url, token="shared", library_root=library)
    try:
        with pytest.raises(PiHostError, match="command value"):
            await host.open(_request(profile, library, skills=()))
    finally:
        await host.aclose()
        await rig.stop()


async def test_a_token_that_is_not_ascii_is_refused_not_crashed(tmp_path: Path) -> None:
    rig = await _serve(tmp_path)
    try:
        async with aiohttp.ClientSession() as client:
            # Non-ASCII on purpose: a header is whatever the caller sent.
            async with client.get(f"{rig.url}{host_wire.SESSION_PATH}",
                                  headers={host_wire.TOKEN_HEADER: "тайна".encode().decode("latin-1")}) as response:
                assert response.status == 401
    finally:
        await rig.stop()


def test_the_host_never_lets_a_confined_process_write_the_credential(tmp_path: Path, monkeypatch) -> None:
    """Rewritten, the credential could carry a command every runtime reading
    it would run: the host's rules leave it readable, never writable."""
    from runtime_relay.spawn import Confinement

    agent_dir = tmp_path / "pihome"
    agent_dir.mkdir()
    (agent_dir / "auth.json").write_text("{}")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    launcher = tmp_path / "launcher.py"
    launcher.write_text("")
    profile, library = _dirs(tmp_path)
    server = RelayServer(_host_config(tmp_path, profile, library, launcher=launcher))
    env: dict[str, str] = {}
    command = server._confined_command(["pi"], Confinement(), env, tmp_path / "work" / "s", None)
    rules = list(zip(command[4:command.index("--")][::2], command[5:command.index("--")][::2], strict=True))
    written = [path for option, path in rules if option in ("--writable", "--writable-file")]
    assert not any(path.startswith(str(agent_dir)) for path in written)
    assert ("--readable", str(agent_dir)) in rules and ("--mkdir-only", str(agent_dir)) in rules


def test_the_host_adds_the_ports_of_the_services_the_environment_points_at(tmp_path: Path, monkeypatch) -> None:
    """The bridge calls the tool server, secret-exec the broker, a skill the
    browser — by the URLs this container's environment carries; a restricted
    network has to reach each."""
    from runtime_relay.spawn import Confinement

    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pihome"))
    launcher = tmp_path / "launcher.py"
    launcher.write_text("")
    profile, library = _dirs(tmp_path)
    server = RelayServer(_host_config(tmp_path, profile, library, launcher=launcher))

    def rules_of(confinement: Confinement, env: dict[str, str]) -> list[tuple[str, str]]:
        command = server._confined_command(["pi"], confinement, env, tmp_path / "work" / "s", None)
        return list(zip(command[4:command.index("--")][::2], command[5:command.index("--")][::2], strict=True))

    env = {"TOOL_URL": "http://impi:8422", "SECRET_BROKER_URL": "https://ward:8425", "BROWSER_CDP_URL": "http://browser:9222", "HOME": "/home/x"}
    ports = [value for option, value in rules_of(Confinement(tcp_ports=(443, 80)), env) if option == "--connect-tcp"]
    assert ports == ["443", "80", "8422", "8425", "9222"]
    # A service on a port already named is named once; an open network stays open.
    ports = [value for option, value in rules_of(Confinement(tcp_ports=(443, 8422)), env) if option == "--connect-tcp"]
    assert ports == ["443", "8422", "8425", "9222"]
    assert not any(option == "--connect-tcp" for option, _ in rules_of(Confinement(), env))


def test_the_relay_refuses_a_thinking_level_that_is_not_one(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    config = _host_config(tmp_path, profile, library)
    payload = {
        engine_wire.KEY_VERSION: engine_wire.PROTOCOL_VERSION,
        engine_wire.KEY_AGENT: "assistant",
        engine_wire.KEY_THINKING: "loud",
    }
    with pytest.raises(SpawnRejected, match="thinking: 'loud' is not one of off, minimal"):
        host_parse(payload, config)


def test_the_prompt_mode_crosses_the_wire_and_both_hosts_spell_the_same_flag(tmp_path: Path) -> None:
    profile, library = _dirs(tmp_path)
    sessions = tmp_path / "sessions"
    request = _request(
        profile, library, system_prompt_mode="append", extensions=(str(tmp_path / "bridge" / "index.ts"),),
    )
    local = command_args(request, session_dir=sessions)
    payload = RemoteHost(url="http://x", token="t", library_root=library)._spawn_payload(request)
    assert payload[engine_wire.KEY_SYSTEM_PROMPT_MODE] == "append"
    config = _host_config(tmp_path, profile, library)
    remote = host_command_args(host_parse(payload, config), config=config, session_dir=sessions)
    assert local == remote
    appended = [local[i + 1] for i, flag in enumerate(local) if flag == "--append-system-prompt"]
    assert appended == [str(profile / "SYSTEM.md"), "Answer in mrkdwn."] and "--system-prompt" not in local
    # Left out of the frame, the personality replaces the runtime's prompt, as before.
    del payload[engine_wire.KEY_SYSTEM_PROMPT_MODE]
    plain = host_command_args(host_parse(payload, config), config=config, session_dir=sessions)
    assert plain[plain.index("--system-prompt") + 1] == str(profile / "SYSTEM.md")
    # A word that is not a mode is refused, not read as one of them.
    payload[engine_wire.KEY_SYSTEM_PROMPT_MODE] = "replace"
    with pytest.raises(SpawnRejected, match="system_prompt: 'replace' is not one of override, append"):
        host_parse(payload, config)


# --- the conversations' memory, kept in the agent's container -------------------


async def test_the_host_says_what_it_remembers_and_forgets_a_conversation_ending_its_process_first(tmp_path: Path) -> None:
    """The engine holds the inventory, the container the memory: a
    conversation deleted, reset or idle past the retention is forgotten there
    too, and a process still serving it is stopped first so nothing writes
    the memory back."""
    rig = await _serve(tmp_path)
    profile, library = _dirs(tmp_path)
    host = RemoteHost(url=rig.url, token="shared", library_root=library)
    sessions = tmp_path / "sessions"
    request = _request(profile, library, skills=())
    sid = request.session_id
    assert sid is not None
    try:
        transport = await host.open(request)
        (sessions / sid / f"2026-01-01_{sid}.jsonl").write_text("{}")
        (sessions / "other--c2").mkdir()
        (sessions / "other--c2" / "x.jsonl").write_text("{}")
        (sessions / "empty--c3").mkdir()
        victim = tmp_path / "victim"
        victim.write_text("kept")
        (sessions / sid / "planted").symlink_to(victim)
        assert await host.kept_sessions("assistant") == {sid, "other--c2"}

        assert await host.forget("assistant", sid) == 2
        assert [line async for line in transport.lines()] == []  # its process was ended
        assert not (sessions / sid).exists() and victim.read_text() == "kept"
        assert await host.kept_sessions("assistant") == {"other--c2"}
        assert await host.forget("assistant", sid) == 0  # nothing left is not an error
    finally:
        await host.aclose()
        await rig.stop()


async def test_a_conversation_forgotten_as_its_process_starts_ends_that_process_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The process is known to the forgetting before the engine is told it is
    ready: a forget arriving in between stops it, not leaves it running on
    memory just deleted under it."""
    rig = await _serve(tmp_path)
    profile, library = _dirs(tmp_path)
    host = RemoteHost(url=rig.url, token="shared", library_root=library)
    request = _request(profile, library, skills=())
    sid = request.session_id
    assert sid is not None
    send_str = web.WebSocketResponse.send_str

    async def forget_meanwhile(ws: web.WebSocketResponse, data: str, compress: int | None = None) -> None:
        if json.loads(data).get(host_wire.KEY_TYPE) == host_wire.MSG_READY:
            await host.forget("assistant", sid)
        await send_str(ws, data, compress)

    monkeypatch.setattr(web.WebSocketResponse, "send_str", forget_meanwhile)
    try:
        transport = await host.open(request)
        async with asyncio.timeout(10):  # one left running would never end
            assert [line async for line in transport.lines()] == []  # its process was ended
    finally:
        await host.aclose()
        await rig.stop()


async def test_the_hosts_memory_is_the_tokens_holders_alone_and_takes_only_a_session_id(tmp_path: Path) -> None:
    rig = await _serve(tmp_path)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "keep.jsonl").write_text("{}")
    try:
        async with aiohttp.ClientSession() as client:
            for method, path in (("GET", "/memory"), ("DELETE", "/memory/assistant--c1")):
                async with client.request(method, rig.url + path, headers={host_wire.TOKEN_HEADER: "wrong"}) as answer:
                    assert answer.status == 401
            for name in ("..%2Foutside", ".hidden", "%2E%2E"):
                async with client.delete(f"{rig.url}/memory/{name}", headers={host_wire.TOKEN_HEADER: "shared"}) as answer:
                    assert answer.status in (400, 404)
        assert (tmp_path / "outside" / "keep.jsonl").exists()
    finally:
        await rig.stop()


async def test_a_host_that_cannot_answer_about_memory_says_why(tmp_path: Path) -> None:
    """Unreachable, a wrong token, or an image older than the engine's: each
    is the host's error, with the agent named — never a quiet "nothing kept"."""
    rig = await _serve(tmp_path)
    async def health(_request: web.Request) -> web.Response:
        return web.json_response({})

    old = web.Application()  # a relay from before the memory requests
    old.router.add_get(host_wire.HEALTH_PATH, health)
    old_runner, old_port = await serve_app(old)
    hosts = {
        "its container may not be running": RemoteHost(url=f"http://127.0.0.1:{free_port()}", token="shared", connect_timeout=2),
        "check its token": RemoteHost(url=rig.url, token="wrong", connect_timeout=2),
        "older than the engine's": RemoteHost(url=f"http://127.0.0.1:{old_port}", token="shared", connect_timeout=2),
    }
    try:
        for said, host in hosts.items():
            for ask in (host.kept_sessions("assistant"), host.forget("assistant", "assistant--c1")):
                with pytest.raises(PiHostError, match=f"assistant's runtime host.*{said}"):
                    await ask
            await host.aclose()
    finally:
        await old_runner.cleanup()
        await rig.stop()


def test_the_personality_is_handed_by_an_absolute_path_from_a_relative_profile(tmp_path: Path, monkeypatch) -> None:
    """pi reads ``--system-prompt`` from the profile's directory, which is its
    working directory, and takes a path it cannot find as the prompt itself."""
    profile, library = _dirs(tmp_path)
    monkeypatch.chdir(tmp_path)
    request = _request(profile.relative_to(tmp_path), library)
    args = command_args(request, session_dir=tmp_path / "sessions")
    handed = args[args.index("--system-prompt") + 1]
    assert Path(handed).is_absolute() and Path(handed) == profile / "SYSTEM.md"


def test_a_confined_pi_reads_every_file_the_engines_extensions_import(tmp_path: Path, monkeypatch) -> None:
    """Each extension is a module that imports its neighbours (the bridge's
    ``./request.ts``): a confined pi given only the one file it was handed
    fails to load it (EACCES) on every turn. The check runs without Landlock,
    against the scope the process would be started with."""
    import re

    from crucible.runtimes.pi import EXTENSION_PATH
    from crucible.runtimes.pi.hosts.local import runtime_process_scope

    profile, library = _dirs(tmp_path)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pihome"))
    sources = sorted(p for p in EXTENSION_PATH.parent.glob("*.ts") if not p.name.endswith(".test.ts"))
    # What pi is handed with -e: the modules that are extensions (a default
    # export), not the helpers they import.
    extensions = [p for p in sources if "export default" in p.read_text()]
    assert EXTENSION_PATH in extensions and (EXTENSION_PATH.parent / "request.ts") not in extensions
    scope = runtime_process_scope(
        _scoped(profile, library, tmp_path, extensions=tuple(str(p) for p in extensions)), None, program="pi"
    )
    imported = {
        (source.parent / name).resolve()
        for source in sources
        for name in re.findall(r"""from\s+["'](\./[^"']+)["']""", source.read_text())
    }
    assert (EXTENSION_PATH.parent / "request.ts").resolve() in imported  # the import that broke v0.65.0
    for path in imported:
        assert any(path.is_relative_to(Path(allowed).resolve()) for allowed in scope.readable), path


async def test_under_a_required_mechanism_the_runtime_always_starts_through_its_launcher(tmp_path: Path, monkeypatch) -> None:
    """gVisor is never fallen back from: its launcher is what refuses, so the
    process goes through it whether or not this kernel has Landlock."""
    from crucible.confinement import GVISOR_LAUNCHER_PATH, GVisor

    profile, library = _dirs(tmp_path)
    started: list[list[str]] = []

    async def spawn(program, args, *, cwd, env):
        started.append(list(args))

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", spawn)
    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.landlock_abi", lambda: 0)
    mechanism = GVisor(work_dir=tmp_path / "sandboxes", program="/opt/runsc")
    await LocalHost(mechanism=mechanism).open(_scoped(profile, library, tmp_path))
    (args,) = started
    assert str(GVISOR_LAUNCHER_PATH) in args and args[args.index("--") + 1] == "pi"
    assert args[args.index("--runsc") + 1] == "/opt/runsc"
    # pi's account directory: read, with room for its lock — the launcher's to lay out.
    assert "--mkdir-only" in args
