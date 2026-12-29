# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""CodexAdapter: OpenAI's Codex behind ``codex-acp``.

The adapter is a node program that starts Codex's app server and speaks ACP
on its stdio. Codex keeps everything of its own — the login, its state
databases, the transcripts — under ``CODEX_HOME``, which the driver points at
the agent's home, so one agent's account is not another's. Its settings reach
it as one JSON object (``CODEX_CONFIG``), merged over whatever a session would
otherwise read: every tool the engine cannot gate is off — the shell above
all, the browser and the computer, image tools, apps, hooks and plugins — web
search is on only when the profile names it, and neither the project's
instruction files nor Codex's own skills are read. What is left is Codex's
patch tool (the port's ``edit`` and ``write``), its web search, and the
engine's tools; every write is asked about (mode ``read-only``), so the
engine's allowlist is the one gate. What Codex would read of its own in the
home — a settings file, instructions — is removed before each process starts:
the home is the process's to write.

Codex's own delegation — the subagents it starts for a task — has no switch:
a subagent's write is asked about like any other, and answered from the same
allowlist. The agent's skills reach Codex as the skills of a directory the
session is opened with (the kit, beside the home).
"""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acp.schema import InitialSessionConfigOption2

from crucible.ports.agent import AgentSpec
from crucible.ports.agent.confirmation import FileChange
from crucible.ports.agent.spec import SYSTEM_PROMPT_OVERRIDE
from crucible.runtimes.acp.adapters.base import (
    AgentLayout,
    SessionTraits,
    never_asked_refusals,
)
from crucible.runtimes.common.homes import keep_only, link_skills
from crucible.runtimes.common.packages import installed_package_dir

KIND = "codex"
DEFAULT_PROGRAM = "codex-acp"
# The model provider Codex calls, as ``runtime.provider`` and a model's
# ``provider/model`` name it: OpenAI, whether through a ChatGPT sign-in or a key.
PROVIDER = "openai"

# The port's built-in tool words, and the tool each is in Codex. ``edit`` and
# ``write`` are both the patch tool: one tool creates, changes and deletes
# files. The words with no tool here, and why each has none (``NO_TOOL_FOR``).
BUILTINS: Mapping[str, str] = {
    "edit": "apply_patch",
    "write": "apply_patch",
    "web_search": "web_search",
}
_THROUGH_THE_SHELL = (
    "Codex reads and searches files through its shell, which the engine keeps off "
    "(its built-ins here: edit, write, web_search)"
)
NO_TOOL_FOR: Mapping[str, str] = {
    **dict.fromkeys(("read", "bash", "grep", "find", "ls"), _THROUGH_THE_SHELL),
    "web_fetch": "Codex has no tool that fetches a page; its web search (web_search) reaches the web at OpenAI's side",
    "ask_user_confirm": (
        "Codex's own question tool is not one the engine maps to it, and the forms it puts are declined"
    ),
}

# The built-ins Codex runs without asking the client first, and why: a person
# cannot be asked about their calls (``runtime.confirm``). Its patch tool is
# the one it asks about.
NEVER_ASKED_ABOUT: Mapping[str, str] = {
    "web_search": "Codex runs its web search at OpenAI's side without asking the engine",
}

# Where Codex keeps its login, state and transcripts.
HOME_ENV = "CODEX_HOME"
# The user's home as the process sees it. Codex reads the skills of the user
# it runs as (``$HOME/.agents/skills``): pointed at its own home, it finds
# none of the engine's user's, and what it could find there goes before every
# start (``USER_SKILLS_DIR``). Confined, the scope's scratch home wins.
USER_HOME_ENV = "HOME"
# Codex's settings, as one JSON object merged into every session's.
CONFIG_ENV = "CODEX_CONFIG"
# The permission mode a session starts in: ``read-only`` asks the client
# before every write, which is how the engine's allowlist gets its say.
MODE_ENV = "INITIAL_AGENT_MODE"
ASKING_MODE = "read-only"
# The adapter's modes that still ask the client before a write: ``read-only``
# alone. ``workspace-write`` writes inside the workspace unasked, ``agent``
# asks only of what Codex's own review calls unsafe, and ``agent-full-access``
# asks of nothing.
ASKING_MODES = frozenset({ASKING_MODE})
# No sign-in through a browser: an agent's process has no person at it.
NO_BROWSER_ENV = {"NO_BROWSER": "1"}
# The engine's model key and endpoint, as this runtime reads them, and the
# way in the adapter takes with a key when the home holds no sign-in.
API_KEY_ENV = "OPENAI_API_KEY"
BASE_URL_ENV = "OPENAI_BASE_URL"
AUTH_REQUEST_ENV = "DEFAULT_AUTH_REQUEST"
API_KEY_AUTH_REQUEST = json.dumps({"methodId": "api-key"})
# The engine's names for the same (the grant the composition hands every agent).
GRANTED_API_KEY = "LLM_API_KEY"
GRANTED_BASE_URL = "LLM_BASE_URL"

# Codex's features the engine turns off: the shell and every way it has to run
# a command or reach out past the engine's gate (the browser, the computer,
# apps, image tools, its own suggestions of tools), and what it would load of
# its own beside the session (hooks, plugins).
FEATURES_OFF = (
    "shell_tool", "unified_exec", "sleep_tool", "image_generation", "in_app_browser", "browser_use",
    "browser_use_external", "computer_use", "apps", "view_image", "tool_suggest", "hooks", "plugins",
)
# And one it turns on: the engine's tool server speaks MCP's 2026-07-28
# revision alone, which Codex's client speaks only with this feature.
FEATURES_ON = ("mcp_2026_07_28",)
WEB_SEARCH_OPTION = "web_search"
WEB_SEARCH_OFF = "disabled"
WEB_SEARCH_ON = "live"
# No AGENTS.md of the project's: the agent's personality is its SYSTEM.md.
PROJECT_DOC_OPTION = "project_doc_max_bytes"
# No skills of Codex's own (it seeds a few of its making into the home): the
# agent's skills are the ones its profile names.
BUNDLED_SKILLS_OFF = {"skills": {"bundled": {"enabled": False}}}
# What Codex would read of its own in the home it is pointed at: its settings
# file (which may run a program after every turn, start MCP servers, name
# other model providers), the environment file it loads beside it (which may
# point it at another endpoint or hand it another key), its global
# instructions, its hooks and the skills of the user it takes the home's
# owner for. The home is the process's to write, so each goes before a
# process starts (``prepare_home``).
OWN_SETTINGS_FILES = ("config.toml", ".env", "AGENTS.md", "AGENTS.override.md", "hooks.json")
HOME_SKILLS_DIR = "skills"
USER_SKILLS_DIR = ".agents"
# Where Codex keeps the way it signed in, and the mode that says the way was
# a key it was handed. Codex signs in with a key once and from then on takes
# the stored one over the key in its environment, so a key changed or
# withdrawn would never reach it: a stored key goes before every start, and
# the key the engine hands now is the one it signs in with. A ChatGPT
# sign-in is the person's and is never touched.
AUTH_FILE = "auth.json"
AUTH_MODE_FIELD = "auth_mode"
STORED_KEY_MODE = "apikey"
# Where Codex finds the skills of a directory a session is opened with
# (``additionalDirectories``): the kit is laid out so, skills in it alone.
KIT_SKILLS_DIR = Path(".agents") / "skills"

# The session options the adapter exposes: the model and the effort.
MODEL_OPTION = "model"
EFFORT_OPTION = "reasoning_effort"
# The port's thinking levels, and Codex's effort for each — the same words,
# from low up (the profile refuses the levels below, as for every adapter
# here). Codex's own levels past max hand work to subagents and are not
# offered.
EFFORT_BY_THINKING: Mapping[str, str] = {
    "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max",
}
# Codex names no tool on a call; the protocol's kind of call says which of
# its tools it is — with the shell off, only the patch tool writes, moves or
# deletes a file, and only web search fetches. A call of the engine's tools is
# told by its title (``permissions``), whatever its kind.
PATCH_KINDS = ("edit", "delete", "move")
SEARCH_KINDS = ("fetch", "search")
# Where the adapter names the model of a turn: on the prompt's response.
MODEL_USAGE_META = ("quota", "model_usage")


# Codex itself, as the adapter brings it: the ``@openai/codex`` package in the
# same node_modules. Signing an agent in is its job (``codex login``), and so
# is saying whether there is a sign-in to use.
CLI_NAME = "codex"
_CLI_PACKAGE = Path("@openai") / "codex" / "bin" / "codex.js"
# Signing in with a code typed at OpenAI's page, for a terminal no browser
# opens from.
DEVICE_AUTH_FLAG = "--device-auth"
AUTH_SUBSCRIPTION = "chatgpt"
AUTH_API_KEY = "api_key"
AUTH_NONE = "none"
_STATUS_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class AuthStatus:
    """Whether an agent's home holds something Codex can call the model with,
    and what: a ChatGPT sign-in (``AUTH_SUBSCRIPTION``), a key it stored, or
    nothing. ``error`` says why the question could not be answered — the CLI
    missing, or saying something it does not say."""

    logged_in: bool = False
    method: str = AUTH_NONE
    error: str = ""


def cli_path(program: str = DEFAULT_PROGRAM) -> str:
    """The Codex CLI beside the adapter ``program``: the ``@openai/codex``
    package in the same node_modules, or nested in the adapter's own.
    ``codex`` on PATH when the adapter is not installed as a package."""
    package = installed_package_dir(program)
    if package is not None:
        root = package.parent.parent if package.parent.name.startswith("@") else package.parent
        for candidate in (root / _CLI_PACKAGE, package / "node_modules" / _CLI_PACKAGE):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return CLI_NAME


_SIGNED_IN = re.compile(r"^Logged in using (.+)$", re.MULTILINE)


def auth_status(cli: str, env: Mapping[str, str], *, timeout_s: float = _STATUS_TIMEOUT_S) -> AuthStatus:
    """What ``codex login status`` says of the home ``env`` points at
    (``HOME_ENV``). A key the engine grants is not a sign-in the CLI sees:
    the caller counts it. Never raises: a CLI that is missing, hangs or
    answers something else is a status with ``error`` set."""
    try:
        done = subprocess.run(
            [cli, "login", "status"], env=dict(env), capture_output=True, text=True, timeout=timeout_s,
            stdin=subprocess.DEVNULL, check=False,
        )
    except FileNotFoundError:
        return AuthStatus(error=f"{cli} is not installed")
    except subprocess.TimeoutExpired:
        return AuthStatus(error=f"{cli} login status did not answer in {timeout_s:.0f}s")
    said = f"{done.stdout}\n{done.stderr}"
    signed = _SIGNED_IN.search(said)
    if done.returncode == 0 and signed:
        way = signed.group(1).lower()
        return AuthStatus(logged_in=True, method=AUTH_SUBSCRIPTION if "chatgpt" in way else AUTH_API_KEY)
    if "Not logged in" in said:
        return AuthStatus()
    tail = said.strip().splitlines()
    return AuthStatus(error=f"{cli} login status said: {tail[-1] if tail else f'exit {done.returncode}'}")


def forget_stored_key(home: Path) -> bool:
    """Remove the key Codex stored in ``home`` when it signed in with one;
    True when it did. Only the mode is read: a ChatGPT sign-in, a file that
    is not Codex's or one that cannot be read stays as it is."""
    stored = home / AUTH_FILE
    if stored.is_symlink() or not stored.is_file():
        return False
    try:
        mode = json.loads(stored.read_text()).get(AUTH_MODE_FIELD)
    except (OSError, ValueError, AttributeError):
        return False
    if mode != STORED_KEY_MODE:
        return False
    stored.unlink()
    return True


def codex_config(builtins: Iterable[str]) -> dict[str, Any]:
    """The settings every session of an agent runs with, its built-ins
    (Codex's names) given: the features off, web search on only when the
    profile names it, no project instructions."""
    return {
        "features": {**dict.fromkeys(FEATURES_OFF, False), **dict.fromkeys(FEATURES_ON, True)},
        WEB_SEARCH_OPTION: WEB_SEARCH_ON if BUILTINS["web_search"] in builtins else WEB_SEARCH_OFF,
        PROJECT_DOC_OPTION: 0,
        **BUNDLED_SKILLS_OFF,
    }


class CodexAdapter:
    kind = KIND
    provider = PROVIDER
    asking_modes = ASKING_MODES
    traits = SessionTraits()

    def __init__(self, program: str = DEFAULT_PROGRAM) -> None:
        self.program = program

    def command(self) -> list[str]:
        return [self.program]

    def environment(self, home: Path, granted: Mapping[str, str], builtins: Sequence[str]) -> dict[str, str]:
        env = {
            HOME_ENV: str(home), USER_HOME_ENV: str(home), CONFIG_ENV: json.dumps(codex_config(builtins), sort_keys=True), MODE_ENV: ASKING_MODE,
            **NO_BROWSER_ENV,
        }
        if granted.get(GRANTED_API_KEY):
            env[API_KEY_ENV] = granted[GRANTED_API_KEY]
            env[AUTH_REQUEST_ENV] = API_KEY_AUTH_REQUEST
        if granted.get(GRANTED_BASE_URL):
            env[BASE_URL_ENV] = granted[GRANTED_BASE_URL]
        return env

    def fixed_environment(self, home: Path) -> dict[str, str]:
        return {}  # pointed at its home by its own variable

    def environment_as_root(self) -> dict[str, str]:
        return {}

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
        command = args.get("command")
        return " ".join(map(str, command)) if isinstance(command, list) else str(command or "")

    def changes_made(self, tool: str, args: Mapping[str, Any], shown: tuple[FileChange, ...]) -> tuple[FileChange, ...]:
        return shown  # a patch says where it applies

    def failure_said(self, text: str) -> str:
        return ""  # a failed model call fails the prompt

    def is_builtin(self, name: str) -> bool:
        return name in BUILTINS

    def builtin_tools(self, names: Iterable[str], *, skills: bool) -> tuple[str, ...]:
        # No tool runs a skill here: Codex hands the model a skill it names.
        return tuple(dict.fromkeys(BUILTINS[name] for name in names if name in BUILTINS))

    def refusals(self, spec: AgentSpec) -> list[str]:
        found = [
            f"runtime.tools {name!r} has no tool on this runtime: {NO_TOOL_FOR[name]}"
            for name in spec.tools if name in NO_TOOL_FOR
        ]
        found += never_asked_refusals(spec, NEVER_ASKED_ABOUT)
        if spec.system_prompt_mode == SYSTEM_PROMPT_OVERRIDE:
            found.append(
                "runtime.system_prompt 'override' is not available on this runtime: Codex takes SYSTEM.md "
                "after its own prompt only (set system_prompt: append)"
            )
        return found

    def session_options(self, *, model: str | None, thinking: str) -> list[Any]:
        options: list[Any] = []
        if model:
            options.append(InitialSessionConfigOption2(config_id=MODEL_OPTION, value=model))
        if thinking:
            options.append(InitialSessionConfigOption2(config_id=EFFORT_OPTION, value=EFFORT_BY_THINKING[thinking]))
        return options

    def lay_out_skills(self, kit: Path, agent: str, skills: Sequence[str]) -> None:
        # A directory of the session's is a workspace to Codex — its project
        # settings and instructions as much as its skills — so the kit holds
        # the skills and nothing that was not put there this time.
        skills_dir = kit / KIT_SKILLS_DIR
        keep_only(kit, (skills_dir.parent.name,))
        skills_dir.parent.mkdir(exist_ok=True)
        keep_only(skills_dir.parent, (skills_dir.name,))
        link_skills(skills_dir, skills)

    def additional_directories(self, skills_kit: Path | None) -> list[str]:
        return [str(skills_kit)] if skills_kit is not None else []

    def prepare_home(self, home: Path, granted: Mapping[str, str]) -> None:
        for name in (*OWN_SETTINGS_FILES, HOME_SKILLS_DIR, USER_SKILLS_DIR):
            entry = home / name
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            elif entry.exists() or entry.is_symlink():
                entry.unlink()
        forget_stored_key(home)

    def session_meta(self, builtins: Sequence[str], skills_kit: Path | None) -> dict[str, Any]:
        return {}  # everything of Codex's own goes in its environment (CONFIG_ENV)

    def tool_named(self, call: Mapping[str, Any]) -> str:
        if call.get("name"):
            return ""  # named after all: the name decides, not the kind
        kind = call.get("kind")
        if kind in PATCH_KINDS:
            return BUILTINS["edit"]
        if kind in SEARCH_KINDS:
            return BUILTINS["web_search"]
        return ""

    def model_named(self, meta: Any) -> str:
        quota = meta.get(MODEL_USAGE_META[0]) if isinstance(meta, Mapping) else None
        used = quota.get(MODEL_USAGE_META[1]) if isinstance(quota, Mapping) else None
        if isinstance(used, list) and used and isinstance(used[0], Mapping):
            return str(used[0].get("model") or "")
        return ""
