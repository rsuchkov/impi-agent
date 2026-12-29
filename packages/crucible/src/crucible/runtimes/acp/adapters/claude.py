# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ClaudeAdapter: Claude Code behind ``claude-agent-acp``.

The adapter is a node program that embeds the Claude Agent SDK and speaks ACP
on its stdio. It keeps everything of its own — the login, the settings, the
transcripts it writes by itself — under ``CLAUDE_CONFIG_DIR``, which the driver
points at the agent's home, so one agent's account is not another's and a
process confined to its home can still run. Its built-in tools go by their own
names (``Read``, ``Bash``, …); the port's words are translated here, so an
``agent.yaml`` reads the same whichever runtime runs it. The SDK's own tool
list is kept to those names (``claudeCode.options.tools``), so a tool the
profile left out does not exist for the model; and the session runs in mode
``default``, in which Claude Code asks the client about the calls it would ask
a person about — an edit or a write, a command it does not judge read-only, a
read outside the working directory — and runs the rest unasked.
"""

import dataclasses
import json
import os
import subprocess
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acp.schema import InitialSessionConfigOption2

from crucible.ports.agent import AgentSpec
from crucible.ports.agent.confirmation import FileChange
from crucible.private_files import write_private
from crucible.runtimes.acp.adapters.base import (
    AgentLayout,
    SessionTraits,
    never_asked_refusals,
)
from crucible.runtimes.common.homes import keep_only, link_skills
from crucible.runtimes.common.packages import installed_package_dir

KIND = "claude"
DEFAULT_PROGRAM = "claude-agent-acp"
# The model provider Claude Code calls, as ``runtime.provider`` and a model's
# ``provider/model`` name it.
PROVIDER = "anthropic"

# The port's built-in tool words, and the SDK tool each is in Claude Code.
# ``find`` and ``ls`` are both ``Glob``: the one tool lists and finds;
# ``ask_user_confirm`` is ``AskUserQuestion``, a question with choices that the
# adapter puts to the client as a form — enabled only for a client that says
# it fills forms.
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
    "ask_user_confirm": "AskUserQuestion",
}
# The built-ins Claude Code never asks the client about before a call, and
# why: a person cannot be asked about their calls (``runtime.confirm``). Every
# other one it asks about the way its default mode asks a person (``ASKING_MODE``).
NEVER_ASKED_ABOUT: Mapping[str, str] = {
    "ask_user_confirm": (
        "Claude Code puts its question to the person as a form, never as a request for permission"
    ),
}
# The tool that runs a skill: added when the agent has any, since a skill
# that cannot be invoked is not a skill.
SKILL_TOOL = "Skill"

# The argument by which its edit tool says it replaces every occurrence of the
# old text, not one.
REPLACE_ALL_ARG = "replace_all"

# Where the adapter keeps its login, settings and transcripts.
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
# The engine's model key and endpoint, as this runtime reads them.
API_KEY_ENV = "ANTHROPIC_API_KEY"
BASE_URL_ENV = "ANTHROPIC_BASE_URL"
# Tells the program it runs in a sandbox: as root it otherwise refuses the
# mode that asks about nothing.
IS_SANDBOX_ENV = "IS_SANDBOX"
# The engine's names for the same (the grant the composition hands every agent).
GRANTED_API_KEY = "LLM_API_KEY"
GRANTED_BASE_URL = "LLM_BASE_URL"
# An agent's process sends nothing home: no usage telemetry, no update checks.
QUIET_ENV = {"DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}

# What Claude Code reads of its own beside the session: nothing. Its settings
# files — the home's and the profile directory's ``settings.json``, with the
# hooks, environment and key helper they may carry — and ``CLAUDE.md`` are not
# loaded: the home is the process's to write, so a settings file there would be
# the model's to plant, and what the engine did not hand the agent does not
# exist for it. Skills, which Claude Code would otherwise find through those
# same settings sources, reach it as a local plugin instead: the kit the
# engine keeps beside the home, with the manifest Claude Code expects.
SETTING_SOURCES_OPTION = "settingSources"
PLUGINS_OPTION = "plugins"
# The MCP servers an agent's process has: the engine's, handed over the
# connection, and no other. A signed-in claude.ai account brings its
# connectors — the person's mail, documents, calendar — which Claude Code
# would offer the model as tools: strictMcpConfig keeps to the servers the
# session names, and the variable turns the connectors off where the
# options do not reach.
STRICT_MCP_OPTION = "strictMcpConfig"
NO_ACCOUNT_CONNECTORS_ENV = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
PLUGIN_MANIFEST = Path(".claude-plugin") / "plugin.json"
PLUGIN_SKILLS_DIR = "skills"
# Where the adapter's own ``_meta`` names the tool of a call, and the model of
# a turn (on the usage update, and on the prompt's response).
TOOL_NAME_META = ("claudeCode", "toolName")
MODEL_META = "_claude/model"
MODEL_USAGE_META = ("quota", "model_usage")
# The session options the adapter exposes (``session/new`` names them): the
# model, the effort, and the permission mode — ``default`` asks the client
# about what Claude Code's default mode would ask a person: edits, shell
# commands it does not judge read-only, reads outside the working directory.
# That is how the engine's allowlist gets its say; a call it runs unasked (a
# read-only command, a read or search inside the working directory, a fetch
# from a host it preapproves) has the allowlist's only.
MODEL_OPTION = "model"
EFFORT_OPTION = "effort"
MODE_OPTION = "mode"
ASKING_MODE = "default"
# The adapter's modes that still ask the client: ``default``, and ``plan``,
# which changes nothing until it is left and asks as ``default`` does. In
# ``acceptEdits`` an edit or a write runs unasked, in ``auto`` Claude Code's
# own classifier decides, and ``bypassPermissions`` asks about nothing.
ASKING_MODES = frozenset({ASKING_MODE, "plan"})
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
    provider = PROVIDER
    asking_modes = ASKING_MODES
    traits = SessionTraits()

    def __init__(self, program: str = DEFAULT_PROGRAM) -> None:
        self.program = program

    def command(self) -> list[str]:
        return [self.program]

    def environment(self, home: Path, granted: Mapping[str, str], builtins: Sequence[str]) -> dict[str, str]:
        env = {CONFIG_DIR_ENV: str(home), **QUIET_ENV, **NO_ACCOUNT_CONNECTORS_ENV}
        if granted.get(GRANTED_API_KEY):
            env[API_KEY_ENV] = granted[GRANTED_API_KEY]
        if granted.get(GRANTED_BASE_URL):
            env[BASE_URL_ENV] = granted[GRANTED_BASE_URL]
        return env

    def fixed_environment(self, home: Path) -> dict[str, str]:
        return {}  # pointed at its home by its own variable

    def environment_as_root(self) -> dict[str, str]:
        # As root it refuses the mode that asks about nothing, unless told so.
        return {IS_SANDBOX_ENV: "1"}

    def lay_out_agent(
        self, kit: Path, *, prompt: str, builtins: Sequence[str], skills: Sequence[str], working_dir: Path,
    ) -> AgentLayout | None:
        return None  # the session carries it

    def delete_command(self, session_id: str) -> list[str]:
        return []  # session/delete

    def delete_leftovers(self, home: Path, session_id: str) -> None:
        return None

    def runs_own_agent(self, commands: Collection[str]) -> bool:
        return False  # it has no other to run

    def command_run(self, args: Mapping[str, Any]) -> str:
        return str(args.get("command") or "")

    def changes_made(self, tool: str, args: Mapping[str, Any], shown: tuple[FileChange, ...]) -> tuple[FileChange, ...]:
        # The diff of an edit that replaces every occurrence shows one.
        if args.get(REPLACE_ALL_ARG) is not True:
            return shown
        return tuple(dataclasses.replace(change, every_occurrence=True) for change in shown)

    def failure_said(self, text: str) -> str:
        return ""  # a failed model call fails the prompt

    def is_builtin(self, name: str) -> bool:
        return name in BUILTINS

    def refusals(self, spec: AgentSpec) -> list[str]:
        return never_asked_refusals(spec, NEVER_ASKED_ABOUT)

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

    def lay_out_skills(self, kit: Path, agent: str, skills: Sequence[str]) -> None:
        # A plugin is loaded whole — hooks, commands, an MCP file beside the
        # skills — so the kit holds the manifest and the skills, and nothing
        # that was not put there this time.
        manifest = kit / PLUGIN_MANIFEST
        keep_only(kit, (manifest.parent.name, PLUGIN_SKILLS_DIR))
        manifest.parent.mkdir(exist_ok=True)
        keep_only(manifest.parent, (manifest.name,))
        write_private(manifest, json.dumps({"name": agent, "description": f"The skills the engine hands {agent}."}))
        link_skills(kit / PLUGIN_SKILLS_DIR, skills)

    def additional_directories(self, skills_kit: Path | None) -> list[str]:
        return []  # the kit is a plugin, named in the session's _meta

    def prepare_home(self, home: Path, granted: Mapping[str, str]) -> None:
        return None  # nothing of the home's is read (SETTING_SOURCES_OPTION)

    def session_meta(self, builtins: Sequence[str], skills_kit: Path | None) -> dict[str, Any]:
        options: dict[str, Any] = {"tools": list(builtins), SETTING_SOURCES_OPTION: [], STRICT_MCP_OPTION: True}
        if skills_kit is not None:
            options[PLUGINS_OPTION] = [{"type": "local", "path": str(skills_kit)}]
        return {"claudeCode": {"options": options}}

    def tool_named(self, call: Mapping[str, Any]) -> str:
        meta = call.get("_meta") or {}
        own = meta.get(TOOL_NAME_META[0]) if isinstance(meta, Mapping) else None
        named = own.get(TOOL_NAME_META[1]) if isinstance(own, Mapping) else None
        return str(named or "")

    def model_named(self, meta: Any) -> str:
        if not isinstance(meta, Mapping):
            return ""
        if meta.get(MODEL_META):
            return str(meta[MODEL_META])
        quota = meta.get(MODEL_USAGE_META[0])
        used = quota.get(MODEL_USAGE_META[1]) if isinstance(quota, Mapping) else None
        if isinstance(used, list) and used and isinstance(used[0], Mapping):
            return str(used[0].get("model") or "")
        return ""
