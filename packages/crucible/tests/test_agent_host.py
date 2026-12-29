# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The engine's side of where a runtime's process runs: what the local host
and a remote one are handed — the profile, the skills, the files — the
environment the child gets and what of the engine's stays out of it, and the
scope the process is confined to.

The other side — the relay that runs the process in another container, and
the tests that put the two sides of the wire together — is the application
repository's.
"""

import json
from pathlib import Path

import pytest

from crucible.runtimes.common.memory import safe_session_id
from crucible.runtimes.pi.errors import PiHostError
from crucible.runtimes.pi.hosts import wire as engine_wire
from crucible.runtimes.pi.hosts.local import (
    LocalHost,
    _environment,
    command_args,
    interactive_args,
)
from crucible.runtimes.pi.hosts.remote import RemoteHost
from crucible.runtimes.pi.spawn import SpawnRequest
from crucible.testing.servers import free_port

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


# --- the conversations' memory, kept in the agent's container -------------------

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
