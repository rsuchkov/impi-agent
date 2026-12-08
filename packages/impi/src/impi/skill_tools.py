"""The support agent's skill-registry tools: browse the shared library, install a
skill, and give it to an agent — the chat-side twin of `impi skill`, sharing the
same core (``crucible.skills``).

Same shape as create_agent: registered globally, named only in the bundled
support agent's allowlist, with a hard in-handler guard. Installing runs someone
else's scripts inside the engine, so it asks for confirmation in chat first.
"""

import asyncio
import os
import shutil
import signal
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from crucible.ports.chat.types import CallPreview, PreviewRow
from crucible.skills import (
    SkillError,
    SkillLibrary,
    assign_skill,
    assigned_skills,
    declared_tools,
    install,
    stage,
    unassign_skill,
)
from crucible.tools.base import Tool, ToolContext, ToolError
from crucible.tools.registry import tool

_SUPPORT_AGENT = "support"

# The skills this application ships. Resolved here rather than in the library:
# `crucible.skills` must not know an application's name or its layout, so the
# app hands it an ordinary directory and the library stays reusable.
BUILTIN_SKILLS_PATH = Path(__file__).parent / "builtin_skills"


# How many of a skill's files the confirmation card lists one by one before
# summarising the rest: enough to see what will run, short enough to read.
_FILES_ON_CARD = 12


def bundled_names() -> list[str]:
    """What ships, so a caller that got the name wrong is told the choices."""
    return sorted(
        p.name for p in BUILTIN_SKILLS_PATH.glob("*") if (p / "SKILL.md").is_file()
    )


def bundled_skill(name: str) -> Path:
    """The directory of a skill that ships in this package.

    A NAME, never a path. The tool below takes this argument from a model, so
    the resolved directory has to be checked back against its parent: joining a
    caller's string onto a path is how `../../etc` becomes a skill source.
    """
    candidate = (BUILTIN_SKILLS_PATH / name).resolve()
    if (
        candidate.parent != BUILTIN_SKILLS_PATH.resolve()
        or not (candidate / "SKILL.md").is_file()
    ):
        raise SkillError(
            f"no bundled skill named {name!r} "
            f"(have: {', '.join(bundled_names()) or 'none'})"
        )
    return candidate


class SkillSettings(BaseSettings):
    """Where the library and the profiles live (env: TOOL_SKILL_*), falling back
    to the engine's own keys so a normal deployment configures nothing extra."""

    model_config = SettingsConfigDict(
        env_prefix="TOOL_SKILL_", env_file=".env", extra="ignore", populate_by_name=True
    )

    skills_path: str = Field(
        default="", validation_alias=AliasChoices("TOOL_SKILL_SKILLS_PATH", "SKILLS_PATH")
    )
    agents_path: str = Field(
        default="", validation_alias=AliasChoices("TOOL_SKILL_AGENTS_PATH", "AGENTS_PATH")
    )

    def library(self) -> SkillLibrary:
        root = self.skills_path or str(Path(self.agents_path or ".") / "_skills")
        return SkillLibrary(root)

    def manifest(self, agent: str) -> Path:
        if not self.agents_path:
            raise ToolError("no agents directory configured (AGENTS_PATH)")
        manifest = Path(self.agents_path) / "agents" / agent / "agent.yaml"
        if not manifest.is_file():
            raise ToolError(f"no agent {agent!r} (looked for {manifest})")
        return manifest


def _config(ctx: ToolContext) -> SkillSettings:
    if ctx.agent_name != _SUPPORT_AGENT:
        raise ToolError("the skill-library tools are restricted to the support agent")
    return ctx.settings if isinstance(ctx.settings, SkillSettings) else SkillSettings()


def _reload_engine() -> bool:
    """Ask the engine to re-read the profiles. The tool server runs inside it, so
    signalling ourselves reaches the same handler as `impi reload`; without this
    an assignment would only take effect after a restart.

    Signalled ONLY when a handler is actually installed: SIGHUP's default action
    is to kill the process, and this same code runs in tests and one-shot CLI
    invocations that never registered one."""
    if signal.getsignal(signal.SIGHUP) in (signal.SIG_DFL, signal.SIG_IGN, None):
        return False
    try:
        os.kill(os.getpid(), signal.SIGHUP)
    except OSError:
        return False
    return True


@tool
class ListSkills(Tool):
    name: ClassVar[str] = "list_skills"
    destructive: ClassVar[bool] = False  # asks, reads or shows; changes nothing
    read_only: ClassVar[bool] = True  # a program may call it (run_python)
    settings_cls: ClassVar[type | None] = SkillSettings
    description: ClassVar[str] = (
        "List the shared skill library: what is installed, what each skill does, "
        "where it came from, and which agents already have it. Use before "
        "installing (it may be there already) or when asked what an agent can do."
    )
    parameters: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        cfg = _config(ctx)
        library = cfg.library()
        users: dict[str, list[str]] = {}
        if cfg.agents_path:
            for manifest in sorted(Path(cfg.agents_path).glob("agents/*/agent.yaml")):
                for name in assigned_skills(manifest):
                    users.setdefault(name, []).append(manifest.parent.name)
        return {
            "library": str(library.root),
            "skills": [
                {
                    "name": s.name,
                    "description": s.description,
                    "version": s.version,
                    "requires_tools": list(s.requires_tools),
                    "source": s.source.describe() if s.source else "local",
                    "assigned_to": users.get(s.name, []),
                }
                for s in library.list()
            ],
        }


@tool
class InstallSkill(Tool):
    name: ClassVar[str] = "install_skill"
    display_name: ClassVar[str] = "Install a skill"
    requires_confirmation: ClassVar[bool] = True
    settings_cls: ClassVar[type | None] = SkillSettings
    description: ClassVar[str] = (
        "Install a skill into the shared library from a directory on disk, a "
        "repository (owner/repo[/path][@ref], or a git URL[#path][@ref]), or — "
        "with bundled=true — the NAME of a skill that ships with impi, such as "
        "web-browsing. Copies the files in and records where they came from. "
        "This does NOT give the skill to any agent — call assign_skill for that."
    )
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "source": {
                "type": "string",
                "description": "Directory path, owner/repo[/path][@ref], git URL, "
                "or — with bundled=true — the name of a skill that ships with impi",
            },
            "name": {
                "type": "string",
                "description": "Install under this name (default: the skill's own)",
            },
            "bundled": {
                "type": "boolean",
                "description": "Read source as the name of a skill that ships with impi",
            },
            "force": {"type": "boolean", "description": "Overwrite an installed skill"},
        },
        "required": ["source"],
    }

    async def describe(self, ctx: ToolContext, args: dict[str, Any]) -> CallPreview | None:
        """The card lists what would land: every file, its size, and which of
        them can run — read from the staged source itself, not from what the
        model says is in it. A skill with executables gets the warning mark: it
        is someone else's code about to run with the agent's tools."""
        cfg = _config(ctx)
        source = str(args.get("source") or "").strip()
        if not source:
            return None
        try:
            if args.get("bundled"):
                source = str(bundled_skill(source))
            with await asyncio.to_thread(stage, source) as staged:
                files = staged.files()
                skill = staged.skill
                origin = staged.source.describe()
        except SkillError:
            return None  # execute() will refuse with the reason; the card shows the arguments
        name = str(args.get("name") or "").strip() or skill.name
        rows = [
            PreviewRow("Skill", name),
            PreviewRow("Description", skill.description),
            PreviewRow("Source", origin),
        ]
        if cfg.library().has(name):
            replaces = (
                str(cfg.library().path_of(name))
                if args.get("force")
                else "an installed skill (refused without force)"
            )
            rows.append(PreviewRow("Replaces", replaces))
        for path, size, executable in files[:_FILES_ON_CARD]:
            note = " — runs" if executable else ""
            rows.append(PreviewRow("File", f"{path} ({size} B){note}"))
        if len(files) > _FILES_ON_CARD:
            rows.append(PreviewRow("Files", f"… and {len(files) - _FILES_ON_CARD} more"))
        return CallPreview(
            title=f"install the skill {name} ({len(files)} file(s))",
            rows=tuple(rows),
            danger=any(executable for _, _, executable in files),
        )

    def caption(self, args: Mapping[str, Any]) -> str | None:
        name = args.get("name") or args.get("source")
        return f"Installing skill {name}" if isinstance(name, str) and name else "Installing a skill"

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        cfg = _config(ctx)
        source = str(args.get("source") or "").strip()
        if not source:
            raise ToolError("source must not be empty")
        try:
            if args.get("bundled"):
                source = str(bundled_skill(source))
            with await asyncio.to_thread(stage, source) as staged:
                files = [
                    {"path": path, "bytes": size, "executable": executable}
                    for path, size, executable in staged.files()
                ]
                skill = install(
                    cfg.library(), staged,
                    name=str(args.get("name") or "").strip(),
                    force=bool(args.get("force")),
                )
        except SkillError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "installed": skill.name,
            "description": skill.description,
            "path": str(skill.path),
            "source": skill.source.describe() if skill.source else source,
            "requires_tools": list(skill.requires_tools),
            # What was copied — the operator should be able to see what will run.
            "files": files,
        }


@tool
class AssignSkill(Tool):
    name: ClassVar[str] = "assign_skill"
    settings_cls: ClassVar[type | None] = SkillSettings
    description: ClassVar[str] = (
        "Give an installed skill to an agent (or take it away with remove=true) "
        "by editing that agent's profile, then reload so it applies on the "
        "agent's next turn. The skill must already be in the library."
    )
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "skill": {"type": "string", "description": "Skill name in the library"},
            "agent": {"type": "string", "description": "Agent that should get it"},
            "remove": {"type": "boolean", "description": "Unassign instead of assign"},
        },
        "required": ["skill", "agent"],
    }

    def caption(self, args: Mapping[str, Any]) -> str | None:
        skill, agent = args.get("skill"), args.get("agent")
        if isinstance(skill, str) and skill and isinstance(agent, str) and agent:
            return f"Giving {agent} the skill {skill}"
        return "Assigning a skill"

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        cfg = _config(ctx)
        skill_name = str(args.get("skill") or "").strip()
        agent = str(args.get("agent") or "").strip()
        if not skill_name or not agent:
            raise ToolError("skill and agent must not be empty")
        manifest = cfg.manifest(agent)
        if args.get("remove"):
            changed = unassign_skill(manifest, skill_name)
            return {"agent": agent, "skill": skill_name, "assigned": False,
                    "changed": changed, "reloaded": _reload_engine()}
        try:
            skill = cfg.library().get(skill_name)
        except SkillError as exc:
            raise ToolError(str(exc)) from exc
        missing = [t for t in skill.requires_tools if t not in declared_tools(manifest)]
        changed = assign_skill(manifest, skill.name)
        result: dict[str, Any] = {
            "agent": agent, "skill": skill.name, "assigned": True,
            "changed": changed, "reloaded": _reload_engine(),
        }
        if missing:
            # The skill is assigned but cannot actually run: say so rather than
            # let it fail silently mid-turn.
            result["warning"] = (
                f"{agent} does not allow the tools this skill needs: "
                f"{', '.join(missing)} — add them to runtime.tools in {manifest}"
            )
        return result


@tool
class RemoveSkill(Tool):
    name: ClassVar[str] = "remove_skill"
    display_name: ClassVar[str] = "Remove a skill"
    requires_confirmation: ClassVar[bool] = True
    settings_cls: ClassVar[type | None] = SkillSettings
    description: ClassVar[str] = (
        "Delete a skill from the shared library. Refuses while an agent still "
        "references it — unassign it there first."
    )
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "Skill name"}},
        "required": ["name"],
    }

    async def describe(self, ctx: ToolContext, args: dict[str, Any]) -> CallPreview | None:
        cfg = _config(ctx)
        name = str(args.get("name") or "").strip()
        library = cfg.library()
        if not library.has(name):
            return None  # execute() refuses; the card shows what was asked for
        skill = library.get(name)
        users = _users_of(cfg, name)
        rows = [
            PreviewRow("Skill", name),
            PreviewRow("Description", skill.description),
            PreviewRow("Path", str(skill.path)),
        ]
        if users:
            rows.append(PreviewRow("Still assigned to", ", ".join(users)))
        return CallPreview(
            title=f"delete the skill {name} from the library", rows=tuple(rows), danger=True
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        cfg = _config(ctx)
        name = str(args.get("name") or "").strip()
        library = cfg.library()
        if not library.has(name):
            raise ToolError(f"no skill {name!r} in {library.root}")
        users = _users_of(cfg, name)
        if users:
            raise ToolError(f"{name} is still assigned to: {', '.join(users)}")
        shutil.rmtree(library.path_of(name))
        return {"removed": name}


def _users_of(cfg: SkillSettings, name: str) -> list[str]:
    """The agents whose profile still names the skill."""
    return [
        manifest.parent.name
        for manifest in sorted(Path(cfg.agents_path or ".").glob("agents/*/agent.yaml"))
        if name in assigned_skills(manifest)
    ]
