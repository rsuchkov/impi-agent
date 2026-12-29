# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""LocalHost: the runtime as a child of this process.

The arrangement there always was, and still the default. This is the only host
that builds a command line, because the flags name paths on THIS filesystem — a
host elsewhere is handed the request and builds its own.
"""

import logging
from collections.abc import Mapping
from pathlib import Path

from crucible.confinement import (
    Landlock,
    Mechanism,
    ProcessScope,
    confined_command,
    landlock_abi,
)
from crucible.ports.agent.spec import SYSTEM_PROMPT_APPEND, SYSTEM_PROMPT_FILE
from crucible.private_files import private_dir
from crucible.runtimes.common.environment import process_environment
from crucible.runtimes.common.memory import conversation_memory_dir
from crucible.runtimes.common.scope import runtime_scope
from crucible.runtimes.pi.auth_file import (
    auth_file_path,
    executable_entries,
    runtime_agent_dir,
)
from crucible.runtimes.pi.errors import PiHostError
from crucible.runtimes.pi.spawn import SpawnRequest
from crucible.runtimes.pi.transport import PiTransport, SubprocessTransport

logger = logging.getLogger(__name__)


class LocalHost:
    """Runs the process as a child of this one, in this filesystem."""

    def __init__(self, *, program: str = "pi", mechanism: Mechanism | None = None) -> None:
        self._program = program
        # What holds a process to its scope.
        self._mechanism: Mechanism = mechanism or Landlock()
        self._abi: int | None = None

    async def open(self, request: SpawnRequest) -> PiTransport:
        # A credential the runtime would execute is not one a login wrote:
        # see runtimes/pi/auth_file.py. Nothing starts until it is gone.
        path = auth_file_path()
        entries = executable_entries(path)
        if entries:
            logger.error(
                "refusing to start the runtime: %s holds a value it would run as a "
                "command (%s) — no login writes one; replace the file with a fresh login",
                path, ", ".join(entries),
            )
            raise PiHostError(f"the runtime's credential file holds a command value ({', '.join(entries)})")
        session_dir = self._session_dir(request)
        args = command_args(request, session_dir=session_dir)
        cwd = str(request.cwd or request.profile_dir)
        env = _environment(request)
        if request.process_scope is not None:
            # The scope's variables name paths on this filesystem: its own
            # TMPDIR and HOME, its files directory. HOME is the process's own
            # now; pi still has to find its account.
            env.update(request.process_scope.env)
            env["PI_CODING_AGENT_DIR"] = str(runtime_agent_dir())
        if request.process_scope is not None and self._can_confine():
            scope = runtime_process_scope(request, session_dir, program=self._program, env=env)
            command = confined_command(scope, [self._program, *args], mechanism=self._mechanism)
            return await SubprocessTransport.spawn(command[0], command[1:], cwd=cwd, env=env)
        return await SubprocessTransport.spawn(self._program, args, cwd=cwd, env=env)

    def _can_confine(self) -> bool:
        """Whether a process is started through its mechanism's launcher. A
        mechanism that is required always is — its launcher refuses to run
        anything it cannot hold. Landlock is asked once whether this kernel
        has it: without it a process the application wanted confined runs as
        it always did, and the log says so the first time."""
        if self._mechanism.fails_closed:
            return True
        if self._abi is None:
            self._abi = landlock_abi()
            if not self._abi:
                logger.warning(
                    "this kernel has no Landlock: runtime processes run unconfined, "
                    "whatever confinement level their agents ask for"
                )
        return bool(self._abi)

    async def aclose(self) -> None:
        return

    @staticmethod
    def _session_dir(request: SpawnRequest) -> Path | None:
        # A memoryless run keeps nothing, so it is given nowhere to keep it.
        if request.session_dir is None or request.session_id is None:
            return None
        # Per agent (sanitized ids can collide across agents), per conversation
        # (a confined process writes its own memory and no other), and an
        # ABSOLUTE path — a relative --session-dir resolves from the process's
        # own cwd (the profile dir), scattering session files into the agents dir.
        base = request.session_dir.resolve()
        # Conversation memory: the owner's alone, the agent's directory too.
        private_dir(base / request.agent)
        return private_dir(conversation_memory_dir(base, request.agent, request.session_id))


def command_args(request: SpawnRequest, *, session_dir: Path | None) -> list[str]:
    """The command line for one spawn. Pure: the caller owns any directory that
    has to exist first, so the mapping from request to flags stays assertable."""
    # --approve: RPC mode shows no trust prompt and otherwise ignores the
    # project's own resources (system prompt, permission policy). Approving for
    # the run loads them from the agent's profile dir.
    args = ["--mode", "rpc", "--approve"]
    if request.session_id:
        args += ["--session-id", request.session_id]
    else:
        args += ["--no-session"]
    if session_dir is not None:
        args += ["--session-dir", str(session_dir)]
    for ext in request.extensions:
        args += ["-e", ext]
    return args + _profile_args(request)


def extension_dir(extension: str) -> Path:
    """What a confined pi needs to read to load an extension: its directory,
    not the one file. An extension is a module, and a module imports its
    neighbours (the engine's bridge imports ``./request.ts``); a path that is
    a directory already is pi's to look inside."""
    path = Path(extension)
    return path if path.is_dir() else path.parent


def interactive_args(request: SpawnRequest, *, session_dir: Path | None) -> list[str]:
    """The same agent on a terminal, for a person: the profile's flags without
    the engine's. No RPC mode, no tool-bridge extension (there is no engine to
    bridge to), and no session id — the runtime keeps and continues its own
    sessions under ``session_dir``. --approve stays (it is what lets pi read
    the profile's ``.pi/`` settings and permission policy): the profile is the
    operator's own, and a trust prompt on every start would only teach them to
    answer yes."""
    args = ["--approve"]
    if session_dir is not None:
        args += ["--session-dir", str(session_dir)]
    return args + _profile_args(request)


def _profile_args(request: SpawnRequest) -> list[str]:
    """What the PROFILE says, however the process is driven. One place, so the
    engine's runtime and a person's terminal cannot drift apart."""
    # Single capability gate: --tools is the allowlist over built-in, extension
    # and typed tools alike. An empty list yields no tools at all; a built-in an
    # agent wants (e.g. read/bash for skills) is just named in its profile.
    # The personality — the file beside agent.yaml, by path (the text would
    # swell every spawn and every wire frame): in place of pi's own prompt, or
    # appended to it when the profile says so. And no AGENTS.md or CLAUDE.md
    # read from the working directory or above it: what the agent is told is
    # the profile's, not whatever file the agents directory happens to hold.
    # Absolute: pi reads the path from its own working directory, the profile's,
    # and takes a path it cannot find as the prompt's text, without a word.
    personality = str((request.profile_dir / SYSTEM_PROMPT_FILE).absolute())
    prompt_flag = "--append-system-prompt" if request.system_prompt_mode == SYSTEM_PROMPT_APPEND else "--system-prompt"
    args = [prompt_flag, personality, "--no-context-files"]
    args += ["--tools", ",".join(request.tools)]
    # The runtime connects MCP servers on its own (its global mcp.json, and the
    # trusted profile's .pi/mcp.json), and --tools does not remove their tools:
    # without this the allowlist would stop being the only gate.
    args += ["--no-mcp"]
    # No ambient skill discovery — each agent gets EXACTLY its declared skills
    # (this also closes the ancestor-dir walk-up the agents directory would leak).
    args += ["--no-skills"]
    for skill in request.skills:
        args += ["--skill", skill]
    if request.provider:
        args += ["--provider", request.provider]
    if request.model:
        args += ["--model", request.model]
    if request.thinking:
        args += ["--thinking", request.thinking]
    # Extra system-prompt text (e.g. the gateway's response-formatting rules).
    if request.append_system_prompt:
        args += ["--append-system-prompt", request.append_system_prompt]
    return args


# The runtime's own knobs, inherited beside the base set every process gets.
RUNTIME_OWN_ENV = ("PI_*",)


def _environment(request: SpawnRequest) -> dict[str, str]:
    """What the child is started with (``runtimes.common.environment``), the
    runtime's own variables included."""
    return process_environment(
        env=request.env, inherit=request.inherit, inherit_all=request.inherit_all,
        env_files=request.env_files, also=RUNTIME_OWN_ENV,
    )


def runtime_process_scope(
    request: SpawnRequest, session_dir: Path | None, *, program: str, env: Mapping[str, str] | None = None,
) -> ProcessScope:
    """The application's scope for this process plus what the runtime needs
    (``runtimes.common.scope``): here, the files pi is handed — the profile,
    its skills, the extensions, the tool manifest — its memory for this
    session, and its account directory — read, with room for the lock it takes
    beside the credential and nothing else creatable there. Not written: a
    process that could rewrite the credential could plant a command every
    other process would run (auth_file.py); the application keeps the login
    fresh instead (auth_refresh.py)."""
    assert request.process_scope is not None
    agent_dir = runtime_agent_dir()
    readable = [request.profile_dir, *(Path(s) for s in request.skills)]
    readable += [extension_dir(e) for e in request.extensions]
    readable += list(request.env_files.values())
    readable.append(agent_dir)
    return runtime_scope(
        request.process_scope,
        program=program,
        readable=readable,
        writable=[session_dir] if session_dir is not None else [],
        mkdir_only=[agent_dir],
        granted=request.env,
        env=env if env is not None else _environment(request),
    )
