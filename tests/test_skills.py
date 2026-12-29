"""The support agent's tools over the skill library: listing, installing,
assigning and removing a skill, and what each says before it acts."""

from pathlib import Path

import pytest

from crucible.skills import (
    assign_skill,
)

# The front matter Claude / Hermes / ClawHub all write — the reason a skill from
# any of them can be installed here unchanged.
SKILL_MD = """---
name: greek-tutor
description: Teaches Greek vocabulary with spaced repetition
version: 1.2.0
requires_tools: [read, bash]
tags: [language, tutoring]
category: education
metadata:
  hermes:
    config: {}
---

# Greek tutor

Run `scripts/drill.sh` to start a session.
"""


def _write_skill(path: Path, *, body: str = SKILL_MD, script: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(body, encoding="utf-8")
    if script:
        scripts = path / "scripts"
        scripts.mkdir(exist_ok=True)
        drill = scripts / "drill.sh"
        drill.write_text("#!/bin/sh\necho drill\n", encoding="utf-8")
        drill.chmod(0o755)
    return path


# --- assignment ----------------------------------------------------------------

AGENT_YAML = """\
name: greek-teacher              # MUST equal the directory name
display_name: Greek Teacher
role: language-tutor
description: Greek tutor

runtime:
  provider: openai-codex         # the comment that must survive an edit
  model: gpt-5.5
  timeout: 180
  tools:
    - read
    - bash
  skills:
    - vocabulary-trainer         # the agent's own skill
"""


def _agent(tmp_path: Path, body: str = AGENT_YAML) -> Path:
    manifest = tmp_path / "agents" / "greek-teacher" / "agent.yaml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(body, encoding="utf-8")
    (manifest.parent / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    return manifest


# --- the support agent's tools ---------------------------------------------------

def _tool_ctx(tmp_path: Path, agent: str = "support"):
    from crucible.tools.base import ToolContext
    from impi.skill_tools import SkillSettings

    class _Directory:
        def agent_user_ids(self) -> dict:
            return {}

    settings = SkillSettings(
        _env_file=None,  # hermetic: never read the developer's real .env  # pyright: ignore[reportCallIssue]
        skills_path=str(tmp_path / "library"),
        agents_path=str(tmp_path),
    )
    return ToolContext(agent_name=agent, directory=_Directory(), settings=settings)  # type: ignore[arg-type]


async def test_tools_are_restricted_to_the_support_agent(tmp_path: Path) -> None:
    from crucible.tools.base import ToolError
    from impi.skill_tools import ListSkills

    with pytest.raises(ToolError, match="restricted to the support agent"):
        await ListSkills().execute(_tool_ctx(tmp_path, agent="assistant"), {})


async def test_list_skills_reports_who_uses_what(tmp_path: Path) -> None:
    from impi.skill_tools import ListSkills

    _write_skill(tmp_path / "library" / "greek-tutor")
    manifest = _agent(tmp_path)
    assign_skill(manifest, "greek-tutor")

    result = await ListSkills().execute(_tool_ctx(tmp_path), {})

    assert [s["name"] for s in result["skills"]] == ["greek-tutor"]
    assert result["skills"][0]["assigned_to"] == ["greek-teacher"]
    assert result["skills"][0]["requires_tools"] == ["read", "bash"]


async def test_install_skill_reports_the_files_it_copied(tmp_path: Path) -> None:
    from impi.skill_tools import InstallSkill

    source = _write_skill(tmp_path / "src" / "greek-tutor")

    result = await InstallSkill().execute(_tool_ctx(tmp_path), {"source": str(source)})

    assert result["installed"] == "greek-tutor"
    # The operator must be able to see what will run inside the engine.
    assert {"path": "scripts/drill.sh", "bytes": 21, "executable": True} in result["files"]


async def test_assign_skill_warns_when_the_agent_lacks_the_tools(tmp_path: Path) -> None:
    from impi.skill_tools import AssignSkill

    _write_skill(tmp_path / "library" / "greek-tutor")
    _agent(tmp_path, AGENT_YAML.replace("    - read\n    - bash\n", "    - read\n"))

    result = await AssignSkill().execute(
        _tool_ctx(tmp_path), {"skill": "greek-tutor", "agent": "greek-teacher"}
    )

    assert result["assigned"] is True and result["changed"] is True
    assert "bash" in result["warning"]


async def test_remove_skill_refuses_while_assigned(tmp_path: Path) -> None:
    from crucible.tools.base import ToolError
    from impi.skill_tools import RemoveSkill

    _write_skill(tmp_path / "library" / "greek-tutor")
    assign_skill(_agent(tmp_path), "greek-tutor")

    with pytest.raises(ToolError, match="still assigned to: greek-teacher"):
        await RemoveSkill().execute(_tool_ctx(tmp_path), {"name": "greek-tutor"})


async def test_install_skill_describes_the_files_that_would_land(tmp_path: Path) -> None:
    from impi.skill_tools import InstallSkill

    source = _write_skill(tmp_path / "src" / "greek-tutor")
    preview = await InstallSkill().describe(_tool_ctx(tmp_path), {"source": str(source)})

    assert preview is not None
    assert preview.title == "install the skill greek-tutor (2 file(s))"
    assert preview.danger is True  # scripts/drill.sh is executable: it will run
    files = [row.value for row in preview.rows if row.label == "File"]
    assert files == ["SKILL.md (%d B)" % len(SKILL_MD), "scripts/drill.sh (21 B) — runs"]
    assert {row.label: row.value for row in preview.rows}["Source"] == str(source)


async def test_install_skill_without_executables_is_not_marked_dangerous(tmp_path: Path) -> None:
    from impi.skill_tools import InstallSkill

    source = _write_skill(tmp_path / "src" / "greek-tutor", script=False)
    preview = await InstallSkill().describe(_tool_ctx(tmp_path), {"source": str(source)})

    assert preview is not None and preview.danger is False


async def test_install_skill_describe_gives_up_on_a_source_it_cannot_read(tmp_path: Path) -> None:
    from impi.skill_tools import InstallSkill

    preview = await InstallSkill().describe(_tool_ctx(tmp_path), {"source": str(tmp_path / "no")})
    assert preview is None  # the card falls back to the arguments; execute() says why


async def test_remove_skill_describes_what_would_be_deleted(tmp_path: Path) -> None:
    from impi.skill_tools import RemoveSkill

    _write_skill(tmp_path / "library" / "greek-tutor")
    assign_skill(_agent(tmp_path), "greek-tutor")
    preview = await RemoveSkill().describe(_tool_ctx(tmp_path), {"name": "greek-tutor"})

    assert preview is not None and preview.danger is True
    rows = {row.label: row.value for row in preview.rows}
    assert rows["Skill"] == "greek-tutor"
    assert rows["Still assigned to"] == "greek-teacher"
    assert await RemoveSkill().describe(_tool_ctx(tmp_path), {"name": "ghost"}) is None
