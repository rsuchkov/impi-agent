"""The skills screen: the library's engine screens — a command the engine
answers itself, and clicks that redraw the same message — showing the skill
library and assigning from it."""

from pathlib import Path

from crucible.interactions.screens import (
    ScreenRegistry,
    ScreenState,
)
from crucible.skills import SkillLibrary
from impi.skill_screen import PAGE_SIZE, SkillScreen
from tests.test_skills import AGENT_YAML, _write_skill


def _text(view) -> str:
    """Everything a view renders, for asserting on content."""
    return "\n".join(c.text for c in view.cards)


# --- the /skills screen -----------------------------------------------------------

def _library_with(tmp_path: Path, count: int) -> SkillLibrary:
    library = SkillLibrary(tmp_path / "library")
    for i in range(count):
        _write_skill(
            library.root / f"skill-{i:02d}",
            body=f"---\nname: skill-{i:02d}\ndescription: number {i}\n---\nbody\n",
            script=False,
        )
    return library


def _agents_dir(tmp_path: Path, *names: str) -> Path:
    for name in names:
        manifest = tmp_path / "agents" / name / "agent.yaml"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(AGENT_YAML.replace("greek-teacher", name), encoding="utf-8")
        (manifest.parent / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    return tmp_path


async def test_skills_screen_pages_through_the_library(tmp_path: Path) -> None:
    screen = SkillScreen(_library_with(tmp_path, PAGE_SIZE + 3), _agents_dir(tmp_path, "tutor"))
    state = ScreenState(screen="skills", agent="assistant")

    first = await screen.render(state, user_id="u1")
    assert "page **1** of **2**" in _text(first)
    assert len(first.cards) == PAGE_SIZE + 1  # a header card plus one per skill
    assert [a.id for a in first.cards[0].actions] == ["next"]  # no "previous" on page 1

    second = await screen.render(state.with_data(page=0, value="next"), user_id="u1")
    assert "page **2** of **2**" in _text(second)
    assert len(second.cards) == 4  # header + the three left on the last page
    assert [a.id for a in second.cards[0].actions] == ["prev"]  # and none after the end


async def test_skills_screen_opens_a_skill_and_assigns_it(tmp_path: Path) -> None:
    reloads: list[int] = []
    agents = _agents_dir(tmp_path, "tutor", "helper")
    screen = SkillScreen(
        _library_with(tmp_path, 2), agents, reload=lambda: reloads.append(1)
    )
    state = ScreenState(screen="skills", agent="assistant")

    detail = await screen.render(state.with_data(value="open:skill-00"), user_id="u1")
    assert "skill-00" in _text(detail) and "_nobody_" in _text(detail)
    assign = next(a for a in detail.cards[0].actions if a.id == "assign")
    # The human reads the agent name; the value carries the routing.
    assert {(c.label, c.value) for c in assign.options} == {
        ("tutor", "assign:skill-00:tutor"), ("helper", "assign:skill-00:helper"),
    }

    after = await screen.render(
        state.with_data(value="assign:skill-00:tutor"), user_id="u1"
    )

    assert "gave **skill-00** to **tutor**" in _text(after)
    assert "registry:skill-00" in (agents / "agents" / "tutor" / "agent.yaml").read_text()
    assert reloads == [1]  # the agent is told to re-read its profile
    # And the same skill can be taken back.
    back = await screen.render(
        state.with_data(value="unassign:skill-00:tutor"), user_id="u1"
    )
    assert "removed **skill-00** from **tutor**" in _text(back)


async def test_skills_screen_warns_when_the_agent_lacks_the_tools(tmp_path: Path) -> None:
    library = SkillLibrary(tmp_path / "library")
    _write_skill(library.root / "needs-bash")  # its front matter requires read+bash
    agents = _agents_dir(tmp_path, "tutor")
    manifest = agents / "agents" / "tutor" / "agent.yaml"
    manifest.write_text(manifest.read_text().replace("    - bash\n", ""), encoding="utf-8")
    (manifest.parent / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    screen = SkillScreen(library, agents)

    view = await screen.render(
        ScreenState(screen="skills", agent="a").with_data(value="assign:needs-bash:tutor"),
        user_id="u1",
    )

    assert "doesn't allow the tools it needs (bash)" in _text(view)


async def test_skills_screen_asks_for_no_tool_the_agents_runtime_has_none_of(tmp_path: Path) -> None:
    """A runtime with no tool for a word refuses a profile naming it: the
    screen must not tell the person to add it."""
    from impi.runtimes import tools_the_runtime_lacks

    library = SkillLibrary(tmp_path / "library")
    _write_skill(library.root / "needs-bash")  # requires read+bash
    agents = _agents_dir(tmp_path, "tutor")
    manifest = agents / "agents" / "tutor" / "agent.yaml"
    text = manifest.read_text().replace("    - bash\n", "").replace("    - read\n", "")
    manifest.write_text(text.replace("runtime:\n", "runtime:\n  kind: codex\n", 1), encoding="utf-8")
    (manifest.parent / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    screen = SkillScreen(library, agents, lacks=tools_the_runtime_lacks)

    view = await screen.render(
        ScreenState(screen="skills", agent="a").with_data(value="assign:needs-bash:tutor"),
        user_id="u1",
    )

    assert "gave **needs-bash** to **tutor** — live on its next turn" in _text(view)


async def test_skills_screen_says_so_when_the_library_is_empty(tmp_path: Path) -> None:
    screen = SkillScreen(SkillLibrary(tmp_path / "library"), _agents_dir(tmp_path, "tutor"))
    view = await screen.render(ScreenState(screen="skills", agent="a"), user_id="u1")
    assert "library is empty" in _text(view) and view.cards[0].actions == ()


async def test_the_screen_is_reachable_by_its_command_name() -> None:
    registry = ScreenRegistry()
    registry.register(SkillScreen(SkillLibrary("/nowhere"), "/nowhere"))
    assert registry.handles("/skills") and registry.handles("skills")
    assert not registry.handles("summarize")


async def test_the_trigger_word_is_configurable() -> None:
    # A workspace may already use /skills for something else.
    registry = ScreenRegistry()
    registry.register(
        SkillScreen(SkillLibrary("/nowhere"), "/nowhere", command="/Agent-Skills")
    )
    assert registry.handles("/agent-skills")  # normalized: no slash, lower-cased
    assert not registry.handles("skills")  # and the default no longer binds


async def test_a_long_description_is_trimmed_in_the_list_but_not_in_the_detail(tmp_path: Path) -> None:
    # Real-world skills (Anthropic's, say) describe themselves in a paragraph,
    # written for the model that routes to them — a list of those is a wall.
    library = SkillLibrary(tmp_path / "library")
    long_text = "Use this skill whenever " + "the user wants something very specific " * 8
    _write_skill(
        library.root / "docx",
        body=f"---\nname: docx\ndescription: {long_text}\n---\nbody\n",
        script=False,
    )
    screen = SkillScreen(library, _agents_dir(tmp_path, "tutor"))
    state = ScreenState(screen="skills", agent="a")

    listed = _text(await screen.render(state, user_id="u1"))
    detail = _text(await screen.render(state.with_data(value="open:docx"), user_id="u1"))

    assert "…" in listed and len(listed) < len(long_text)
    assert long_text.strip() in " ".join(detail.split())  # nothing hidden here


async def test_a_skill_carries_its_own_controls(tmp_path: Path) -> None:
    # Both controls live on the skill's card: on a card of their own they read
    # as belonging to nothing.
    screen = SkillScreen(_library_with(tmp_path, 1), _agents_dir(tmp_path, "tutor"))

    view = await screen.render(ScreenState(screen="skills", agent="a"), user_id="u1")

    card = view.cards[1]
    assert "skill-00" in card.text
    assert [a.id for a in card.actions] == ["open", "give"]
    assert card.actions[0].label == "Details"
