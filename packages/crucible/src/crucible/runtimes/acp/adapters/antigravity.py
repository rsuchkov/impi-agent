# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AntigravityAdapter: Google's Antigravity CLI (``agy``), which speaks ACP itself.

There is no wrapper: ``agy acp`` is the program's own server. What sets it
apart is how it takes an agent. A session has no system prompt of the
client's and no list of tools; both are an *agent definition*, a file the
process is told to run by name (``--agent``). The engine writes that file into
its kit beside the home before each start: the prompt whole in place of
Google's, the built-ins the profile names and no other, and the skills as a
list the model reads from (the runtime lists none for an agent defined so).

Four things the runtime would do otherwise are closed here:

- It runs the commands of a project's ``.agents/hooks.json`` without asking,
  the project being the directory a session is opened in and the repository
  around it. A session is therefore opened in the kit, which is a repository
  of its own to end that search, and the prompt names the directory the agent
  works in.
- It reads settings, hooks, instructions, plugins and MCP servers from its
  home, the process's to write: they go before every start, and the engine's
  own settings are put there, which have it ask before every file, command and
  MCP call.
- Told to run an agent it cannot find, it runs its own, with every tool it
  has. The commands a session lists tell the two apart (``OWN_AGENT_COMMANDS``).
- A session resumed keeps the prompt and tools it was opened with. A
  conversation goes on in a copy, which takes the present ones.

Its shell stays off, as Codex's does: the words that need it are refused.
"""

import dataclasses
import hashlib
import json
import logging
import re
import shutil
import subprocess
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml
from acp.schema import InitialSessionConfigOption2

from crucible.ports.agent import AgentSpec
from crucible.ports.agent.confirmation import FileChange
from crucible.ports.agent.spec import SYSTEM_PROMPT_OVERRIDE
from crucible.private_files import private_dir, replace_private
from crucible.runtimes.acp.adapters.base import (
    ENGINE_SERVER_NAME,
    ENGINE_TOOL_PREFIX,
    AgentLayout,
    SessionTraits,
    never_asked_refusals,
)
from crucible.runtimes.common.homes import keep_only
from crucible.skills.library import SkillError, read_front_matter
from crucible.skills.models import SKILL_FILE

logger = logging.getLogger(__name__)

KIND = "antigravity"
DEFAULT_PROGRAM = "agy"
# The model provider, as ``runtime.provider`` and a model's ``provider/model``
# name it: Google serves every model the account has, its own or not.
PROVIDER = "google"

# The port's built-in tool words, and the tool each is here.
READ_TOOL = "read_file"
BUILTINS: Mapping[str, str] = {
    "read": READ_TOOL,
    "edit": "edit_file",
    "write": "write_file",
    "web_search": "search_web",
}
# The argument by which a write adds to the end of a file instead.
APPEND_ARG = "Append"
COMMAND_ARG = "CommandLine"
_THROUGH_THE_SHELL = (
    "Antigravity lists and searches files through its shell, which the engine keeps off "
    "(its built-ins here: read, edit, write, web_search)"
)
NO_TOOL_FOR: Mapping[str, str] = {
    "bash": "the engine keeps Antigravity's shell off (its built-ins here: read, edit, write, web_search)",
    **dict.fromkeys(("grep", "find", "ls"), _THROUGH_THE_SHELL),
    "web_fetch": "the engine maps no tool of Antigravity's to it; its web search (web_search) reaches the web at Google's side",
    "ask_user_confirm": "Antigravity's own question tool is not one the engine maps to it",
}
# The built-ins it runs without asking the client, whatever its settings say.
NEVER_ASKED_ABOUT: Mapping[str, str] = {
    "web_search": "Antigravity runs its web search at Google's side without asking the engine",
}

# Its files are found by the user's home alone.
USER_HOME_ENV = "HOME"
# The desktop's keyring is the user's, one for every agent: with no bus to
# reach it by, the login is a file in the agent's own home.
NO_KEYRING_ENV = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent"}
API_KEY_ENV = "GEMINI_API_KEY"
BASE_URL_ENV = "GOOGLE_GEMINI_BASE_URL"
# The engine's names for the same (the grant the composition hands every agent).
GRANTED_API_KEY = "LLM_API_KEY"
GRANTED_BASE_URL = "LLM_BASE_URL"

# Where the program keeps its own under the home.
GEMINI_DIR = Path(".gemini")
STATE_DIR = GEMINI_DIR / "antigravity-cli"
SETTINGS_FILE = STATE_DIR / "settings.json"
LOGIN_FILE = STATE_DIR / "antigravity-oauth-token-unified"
TRANSCRIPTS_DIR = STATE_DIR / "brain"
# What it would read there as its own: agents, skills, hooks, plugins, rules
# and MCP servers, instructions, and the skills of the user it takes the
# home's owner for.
OWN_FILES = (
    GEMINI_DIR / "config", GEMINI_DIR / "config.json", GEMINI_DIR / "AGENTS.md", GEMINI_DIR / "GEMINI.md", GEMINI_DIR / "skills",
    STATE_DIR / "skills", STATE_DIR / "plugins", STATE_DIR / "mcp_config.json", STATE_DIR / "hooks.json",
    Path(".agents"),
)
# Every action it has a rule for, asked about: reads in the session's
# directory and anything under /tmp would run unasked otherwise. Its shell and
# the web are here in case a definition ever let them through.
ASK_ABOUT = ("read_file(*)", "write_file(*)", "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)")
# The setting that has it call the model with a key rather than a login.
KEY_PROVIDER = {"modelProvider": "gemini"}

ASKING_MODE = "default"
# In every mode it offers, the settings above still have it ask.
ASKING_MODES = frozenset({ASKING_MODE, "accept-edits", "auto", "plan"})
# Commands only its own agent has: one the engine laid out lists none of them.
OWN_AGENT_COMMANDS = frozenset({"browser", "swarm", "teamwork"})

MODEL_OPTION = "model"
EFFORT_OPTION = "thought_level"
EFFORT_BY_THINKING: Mapping[str, str] = {
    "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max",
}

# The kit: a repository of its own, with the definitions in it.
AGENTS_DIR = Path(".agents")
DEFINITIONS_DIR = AGENTS_DIR / "agents"
REPOSITORY_DIR = Path(".git")
REPOSITORY_HEAD = REPOSITORY_DIR / "HEAD"
REPOSITORY_DIRS = (REPOSITORY_DIR / "objects", REPOSITORY_DIR / "refs")
# A definition is read as its process starts. One no process was started with
# for this long is of an earlier profile.
DEFINITION_KEPT_S = 3600.0

# The engine's tools, each declared to the model by its own name rather than
# through a tool that calls any by name.
EAGER_SERVERS_META = "eagerMcpServers"
# What it calls such a tool.
_OWN_TOOL_PREFIX = f"mcp_{ENGINE_SERVER_NAME}_"

# A failed model call, as it is written into the answer.
_FAILURE = re.compile(r"^\u26a0 agent executor error: (.+)", re.MULTILINE | re.DOTALL)
_SESSION_ID = re.compile(r"[0-9a-fA-F-]{36}")
_VERSION_TIMEOUT_S = 30.0


def signed_in(home: Path) -> bool:
    """Whether ``home`` holds a Google sign-in. The file is looked for, never
    read, and the program is not asked: it would run on what the agent's
    process may have left in the home."""
    login = home / LOGIN_FILE
    return login.is_file() and not login.is_symlink()


def program_version(program: str = DEFAULT_PROGRAM, *, timeout_s: float = _VERSION_TIMEOUT_S) -> str:
    """What ``program --version`` says; "" when it is not installed or does
    not answer."""
    found = shutil.which(program)
    if not found:
        return ""
    try:
        done = subprocess.run(
            [found, "--version"], env={USER_HOME_ENV: "/nonexistent", **NO_KEYRING_ENV}, capture_output=True, text=True,
            timeout=timeout_s, stdin=subprocess.DEVNULL, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def sign_in_command(program: str, home: Path) -> tuple[list[str], dict[str, str]]:
    """The sign-in that leaves its login in ``home``, with the variables it
    needs: a link to open and a code to paste, so it works where no browser
    does."""
    return [program, "login", "--no-browser"], {USER_HOME_ENV: str(home), **NO_KEYRING_ENV}


def agent_prompt(prompt: str, *, skills: Sequence[str], working_dir: Path) -> str:
    """The body of a definition: the agent's system prompt, then what the
    runtime tells only its own agent — the directory the work is in, which is
    not the one the session is opened in, and the skills there are."""
    parts = [
        prompt,
        f"Your working directory is {working_dir}. Your file tools take absolute paths only.",
    ]
    listed = [line for line in map(_skill_line, skills) if line]
    if listed:
        parts.append(
            f"You have skills. When one fits the task, read its file with {READ_TOOL} before you start, "
            "and follow it:\n" + "\n".join(listed)
        )
    return "\n\n".join(part for part in parts if part)


def _skill_line(skill: str) -> str:
    path = Path(skill) / SKILL_FILE
    try:
        meta = read_front_matter(path)
    except SkillError as exc:
        logger.warning("a skill is left out of the agent's prompt: %s", exc)
        return ""
    said = " ".join(str(meta.get("description") or "").split())
    return f"- {meta.get('name') or Path(skill).name} ({path}): {said}"


class AntigravityAdapter:
    kind = KIND
    provider = PROVIDER
    asking_modes = ASKING_MODES
    traits = SessionTraits(
        takes_system_prompt=False, takes_options=False, resumes_by_fork=True, commands_tell_agent=True,
    )

    def __init__(self, program: str = DEFAULT_PROGRAM) -> None:
        self.program = program

    def command(self) -> list[str]:
        return [self.program, "acp", "--disable-telemetry"]

    def environment(self, home: Path, granted: Mapping[str, str], builtins: Sequence[str]) -> dict[str, str]:
        key, base_url = granted.get(GRANTED_API_KEY), granted.get(GRANTED_BASE_URL)
        env = {**self.fixed_environment(home), **NO_KEYRING_ENV}
        if key:
            env[API_KEY_ENV] = key
        if base_url:
            env[BASE_URL_ENV] = base_url
        return env

    def fixed_environment(self, home: Path) -> dict[str, str]:
        return {USER_HOME_ENV: str(home)}

    def environment_as_root(self) -> dict[str, str]:
        return {}

    def refusals(self, spec: AgentSpec) -> list[str]:
        found = [
            f"runtime.tools {name!r} has no tool on this runtime: {NO_TOOL_FOR[name]}"
            for name in spec.tools if name in NO_TOOL_FOR
        ]
        found += never_asked_refusals(spec, NEVER_ASKED_ABOUT)
        if spec.system_prompt_mode != SYSTEM_PROMPT_OVERRIDE:
            found.append(
                f"runtime.system_prompt {spec.system_prompt_mode!r} is not available on this runtime: SYSTEM.md is "
                "the agent's whole prompt here (set system_prompt: override, or leave it out)"
            )
        if spec.skills and "read" not in spec.tools:
            found.append("skills need 'read' in runtime.tools on this runtime: the model reads a skill's file itself")
        return found

    def is_builtin(self, name: str) -> bool:
        return name in BUILTINS

    def builtin_tools(self, names: Iterable[str], *, skills: bool) -> tuple[str, ...]:
        # No tool runs a skill here: the model reads its file.
        return tuple(dict.fromkeys(BUILTINS[name] for name in names if name in BUILTINS))

    def session_options(self, *, model: str | None, thinking: str) -> list[Any]:
        # The model first: it decides which levels there are.
        options: list[Any] = []
        if model:
            options.append(InitialSessionConfigOption2(config_id=MODEL_OPTION, value=model))
        if thinking:
            options.append(InitialSessionConfigOption2(config_id=EFFORT_OPTION, value=EFFORT_BY_THINKING[thinking]))
        return options

    def lay_out_skills(self, kit: Path, agent: str, skills: Sequence[str]) -> None:
        return None  # listed in the definition, read where they are

    def lay_out_agent(
        self, kit: Path, *, prompt: str, builtins: Sequence[str], skills: Sequence[str], working_dir: Path,
    ) -> AgentLayout | None:
        # The session is opened here, and the runtime runs what it finds here
        # as a project's own: nothing stays but what the engine puts.
        keep_only(kit, (AGENTS_DIR.name, REPOSITORY_DIR.name))
        private_dir(kit / REPOSITORY_DIR)
        keep_only(kit / REPOSITORY_DIR, (REPOSITORY_HEAD.name, *(directory.name for directory in REPOSITORY_DIRS)))
        private_dir(kit / AGENTS_DIR)
        keep_only(kit / AGENTS_DIR, (DEFINITIONS_DIR.name,))
        # Named by what it says: processes of one agent started with different
        # ones (a conversation's own tools, its own directory) have each its own.
        body = agent_prompt(prompt, skills=skills, working_dir=working_dir)
        digest = hashlib.sha256(json.dumps([body, list(builtins)]).encode()).hexdigest()[:16]
        name = f"{ENGINE_SERVER_NAME}-{digest}"
        front = yaml.safe_dump({
            "name": name, "description": "The agent the engine runs.", "mainAgent": True, "subagent": False,
            "tools": list(builtins), "excludeDefaultComponents": True,
        }, sort_keys=False)
        for directory in REPOSITORY_DIRS:
            private_dir(kit / directory)
        replace_private(kit / REPOSITORY_HEAD, "ref: refs/heads/main\n")
        definitions = private_dir(kit / DEFINITIONS_DIR)
        replace_private(definitions / f"{name}.md", f"---\n{front}---\n{body}\n")
        for other in definitions.iterdir():
            if other.name != f"{name}.md" and time.time() - other.lstat().st_mtime > DEFINITION_KEPT_S:
                other.unlink()
        return AgentLayout(arguments=("--agent", name), cwd=kit)

    def additional_directories(self, skills_kit: Path | None) -> list[str]:
        return []  # the session is opened in the kit

    def prepare_home(self, home: Path, granted: Mapping[str, str]) -> None:
        for directory in (GEMINI_DIR, STATE_DIR):
            if (home / directory).is_symlink():
                (home / directory).unlink()  # nothing below is looked for through a planted link
        for name in OWN_FILES:
            entry = home / name
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            elif entry.exists() or entry.is_symlink():
                entry.unlink()
        self._write_settings(home, keyed=bool(granted.get(GRANTED_API_KEY)))

    def _write_settings(self, home: Path, *, keyed: bool) -> None:
        settings: dict[str, Any] = {"permissions": {"ask": list(ASK_ABOUT)}, **(KEY_PROVIDER if keyed else {})}
        private_dir(home / STATE_DIR)
        replace_private(home / SETTINGS_FILE, json.dumps(settings))

    def delete_command(self, session_id: str) -> list[str]:
        return [self.program, "conversations", "clean", "--yes", session_id]

    def delete_leftovers(self, home: Path, session_id: str) -> None:
        # The transcript in full, which the program leaves behind.
        if not _SESSION_ID.fullmatch(session_id):
            return
        transcript = home / TRANSCRIPTS_DIR / session_id
        if transcript.is_dir() and transcript.resolve() == home.resolve() / TRANSCRIPTS_DIR / session_id:
            shutil.rmtree(transcript)

    def session_meta(self, builtins: Sequence[str], skills_kit: Path | None) -> dict[str, Any]:
        return {"antigravity": {EAGER_SERVERS_META: [ENGINE_SERVER_NAME]}}

    def tool_named(self, call: Mapping[str, Any]) -> str:
        name = str(call.get("name") or "")
        return ENGINE_TOOL_PREFIX + name[len(_OWN_TOOL_PREFIX):] if name.startswith(_OWN_TOOL_PREFIX) else name

    def runs_own_agent(self, commands: Collection[str]) -> bool:
        return not OWN_AGENT_COMMANDS.isdisjoint(commands)

    def command_run(self, args: Mapping[str, Any]) -> str:
        return str(args.get(COMMAND_ARG) or "")

    def changes_made(self, tool: str, args: Mapping[str, Any], shown: tuple[FileChange, ...]) -> tuple[FileChange, ...]:
        if tool == BUILTINS["edit"]:  # it replaces every occurrence, always
            return tuple(dataclasses.replace(change, every_occurrence=True) for change in shown)
        if tool == BUILTINS["write"] and args.get(APPEND_ARG):
            return ()  # shown as the file written whole, which it is not
        return shown

    def failure_said(self, text: str) -> str:
        said = _FAILURE.search(text)
        return said.group(1).strip() if said else ""

    def model_named(self, meta: Any) -> str:
        return ""  # it names none
