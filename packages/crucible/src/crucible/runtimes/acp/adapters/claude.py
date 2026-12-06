"""ClaudeAdapter: Claude Code behind ``claude-agent-acp``.

The adapter is a node program that embeds the Claude Agent SDK and speaks ACP
on its stdio. It keeps everything of its own — the login, the settings, the
transcripts it writes by itself — under ``CLAUDE_CONFIG_DIR``, which the driver
points at the agent's home, so one agent's account is not another's and a
process confined to its home can still run. Its built-in tools go by their own
names (``Read``, ``Bash``, …); the port's words are translated here, so an
``agent.yaml`` reads the same whichever runtime runs it. The SDK's own tool
list is kept to those names (``claudeCode.options.tools``), and every tool use
is asked about (mode ``default``), so the engine's allowlist is the one gate.
"""

import json
import os
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acp.schema import InitialSessionConfigOption2

from crucible.runtimes.common.packages import installed_package_dir

KIND = "claude"
DEFAULT_PROGRAM = "claude-agent-acp"

# The port's built-in tool words, and the SDK tool each is in Claude Code.
# ``find`` and ``ls`` are both ``Glob``: the one tool lists and finds.
BUILTINS: Mapping[str, str] = {
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "bash": "Bash",
    "grep": "Grep",
    "find": "Glob",
    "ls": "Glob",
    "web_search": "WebSearch",
    "web_fetch": "WebFetch",
}
# The tool that runs a skill: added when the agent has any, since a skill
# that cannot be invoked is not a skill.
SKILL_TOOL = "Skill"

# Where the adapter keeps its login, settings and transcripts.
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
# The engine's model key and endpoint, as this runtime reads them.
API_KEY_ENV = "ANTHROPIC_API_KEY"
BASE_URL_ENV = "ANTHROPIC_BASE_URL"
# The engine's names for the same (the grant the composition hands every agent).
GRANTED_API_KEY = "LLM_API_KEY"
GRANTED_BASE_URL = "LLM_BASE_URL"
# An agent's process sends nothing home: no usage telemetry, no update checks.
QUIET_ENV = {"DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}

# The session options the adapter exposes (``session/new`` names them): the
# model, the effort, and the permission mode — ``default`` asks the client
# about every tool use that is not read-only, which is how the engine's
# allowlist gets its say.
MODEL_OPTION = "model"
EFFORT_OPTION = "effort"
MODE_OPTION = "mode"
ASKING_MODE = "default"
# The port's thinking levels this runtime has an effort for (``refusals``
# turns the others away at profile build).
EFFORT_BY_THINKING: Mapping[str, str] = {
    "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max",
}


# Claude Code itself, as the adapter's SDK brings it: a native binary in the
# SDK's platform package, installed beside the adapter in the same
# node_modules. Signing an agent in is its job (``claude auth login``), and so
# is saying whether there is a sign-in to use.
CLI_NAME = "claude"
_SDK_PLATFORM_PACKAGES = "@anthropic-ai/claude-agent-sdk-*"
# What ``claude auth status`` calls the ways in.
AUTH_SUBSCRIPTION = "claude.ai"
AUTH_API_KEY = "api_key"
AUTH_NONE = "none"
_STATUS_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class AuthStatus:
    """Whether an agent's home holds something the runtime can call the model
    with, and what: a Claude subscription (``AUTH_SUBSCRIPTION``, with its
    plan), an API key, or nothing. ``error`` says why the question could not
    be answered — the CLI missing, or saying something other than JSON."""

    logged_in: bool = False
    method: str = AUTH_NONE
    tier: str = ""  # the subscription's tier (max, pro, …); "" for a key or nobody
    error: str = ""


def cli_path(program: str = DEFAULT_PROGRAM) -> str:
    """The Claude Code CLI beside the adapter ``program``: the SDK's platform
    package in the same node_modules holds the native binary. ``claude`` on
    PATH when the adapter is not installed as a package or brings none."""
    package = installed_package_dir(program)
    if package is not None:
        root = package.parent.parent if package.parent.name.startswith("@") else package.parent
        nested = root / "@anthropic-ai" / "claude-agent-sdk" / "node_modules"
        for base in (root, nested):
            for candidate in sorted(base.glob(f"{_SDK_PLATFORM_PACKAGES}/{CLI_NAME}")):
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
    return CLI_NAME


def auth_status(cli: str, env: Mapping[str, str], *, timeout_s: float = _STATUS_TIMEOUT_S) -> AuthStatus:
    """What ``claude auth status`` says of the home ``env`` points at
    (``CONFIG_DIR_ENV``; a key in the env counts as a way in). Never raises:
    a CLI that is missing, hangs or answers something else is a status with
    ``error`` set."""
    try:
        done = subprocess.run(
            [cli, "auth", "status", "--json"], env=dict(env), capture_output=True, text=True, timeout=timeout_s,
            stdin=subprocess.DEVNULL, check=False,
        )
    except FileNotFoundError:
        return AuthStatus(error=f"{cli} is not installed")
    except subprocess.TimeoutExpired:
        return AuthStatus(error=f"{cli} auth status did not answer in {timeout_s:.0f}s")
    try:
        data = json.loads(done.stdout)
    except ValueError:
        tail = (done.stderr or done.stdout).strip().splitlines()
        return AuthStatus(error=f"{cli} auth status said: {tail[-1] if tail else f'exit {done.returncode}'}")
    if not isinstance(data, dict):
        return AuthStatus(error=f"{cli} auth status answered something other than a status")
    method = str(data.get("authMethod") or AUTH_NONE)
    tier = str(data.get("subscriptionType") or data.get("planTier") or "") if method == AUTH_SUBSCRIPTION else ""
    return AuthStatus(logged_in=bool(data.get("loggedIn")), method=method, tier=tier)


class ClaudeAdapter:
    kind = KIND

    def __init__(self, program: str = DEFAULT_PROGRAM) -> None:
        self.program = program

    def command(self) -> list[str]:
        return [self.program]

    def environment(self, home: Path, granted: Mapping[str, str]) -> dict[str, str]:
        env = {CONFIG_DIR_ENV: str(home), **QUIET_ENV}
        if granted.get(GRANTED_API_KEY):
            env[API_KEY_ENV] = granted[GRANTED_API_KEY]
        if granted.get(GRANTED_BASE_URL):
            env[BASE_URL_ENV] = granted[GRANTED_BASE_URL]
        return env

    def is_builtin(self, name: str) -> bool:
        return name in BUILTINS

    def builtin_tools(self, names: Iterable[str], *, skills: bool) -> tuple[str, ...]:
        own = [BUILTINS[name] for name in names if name in BUILTINS]
        if skills:
            own.append(SKILL_TOOL)
        return tuple(dict.fromkeys(own))

    def session_options(self, *, model: str | None, thinking: str) -> list[Any]:
        options: list[Any] = [InitialSessionConfigOption2(config_id=MODE_OPTION, value=ASKING_MODE)]
        if model:
            options.append(InitialSessionConfigOption2(config_id=MODEL_OPTION, value=model))
        if thinking:
            options.append(InitialSessionConfigOption2(config_id=EFFORT_OPTION, value=EFFORT_BY_THINKING[thinking]))
        return options

    def session_meta(self, builtins: Sequence[str]) -> dict[str, Any]:
        return {"claudeCode": {"options": {"tools": list(builtins)}}}
