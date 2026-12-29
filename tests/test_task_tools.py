"""Scheduling from a turn: the tools an agent is given, over the library's
admin service."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from crucible.ports.chat.types import KIND_DM
from crucible.scheduler.admin import TaskAdmin
from crucible.store.base import MODE_PROMPT, STATE_IDLE, STATE_PAUSED
from crucible.store.sql import SqlStore, sqlite_url
from crucible.tools.base import CAP_SCHEDULER, ToolContext, ToolError
from impi.task_tools import CancelTask, ListTasks, PauseTask, ScheduleTask

NOW = datetime(2026, 8, 7, 10, 0, tzinfo=timezone.utc)  # a Friday


BELGRADE = "Europe/Belgrade"


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeDirectory:
    def agent_user_ids(self):
        return frozenset()

    def list_agents(self):
        return []


@pytest.fixture
async def store(tmp_path: Path):
    opened = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    yield opened
    await opened.close()


async def _admin(store, **over) -> tuple[TaskAdmin, str]:
    """An admin plus the runtime session id of a live DM conversation."""
    record, _ = await store.get_or_create("assistant", "ch1", "dm1", KIND_DM, user_id="u1")
    kwargs = dict(default_timezone="UTC", max_per_agent=50, clock=Clock())
    kwargs.update(over)
    return TaskAdmin(store, store, **kwargs), record.runtime_session_id  # type: ignore[arg-type]


def _ctx(admin: TaskAdmin, session_id: str, *, conversation_id: str = "dm1", user_id: str = "u1") -> ToolContext:
    return ToolContext(
        agent_name="assistant", directory=FakeDirectory(),  # type: ignore[arg-type]
        runtime_session_id=session_id, task_svc=admin, conversation_id=conversation_id, user_id=user_id,
    )


# -- the tools over it ---------------------------------------------------------

async def test_the_schedule_tool_returns_the_preview_for_the_agent_to_read_back(
    store,
) -> None:
    admin, session = await _admin(store, default_timezone=BELGRADE)

    result = await ScheduleTask().execute(
        _ctx(admin, session),
        {"name": "digest", "prompt": "summarize", "schedule": "0 9 * * 1-5"},
    )

    assert result["scheduled"] is True
    assert result["upcoming"][0] == "2026-08-10 09:00 (Europe/Belgrade)"


async def test_the_tools_pass_a_refusal_through_as_a_tool_error(store) -> None:
    admin, session = await _admin(store)

    with pytest.raises(ToolError, match="at least 60s"):
        await ScheduleTask().execute(
            _ctx(admin, session), {"name": "x", "prompt": "y", "schedule": "every 5s"}
        )
    with pytest.raises(ToolError, match="no task"):
        await CancelTask().execute(_ctx(admin, session), {"task": "ghost"})


async def test_the_tools_are_gated_on_the_scheduler_being_on(store) -> None:
    off = ToolContext(agent_name="assistant", directory=FakeDirectory())  # type: ignore[arg-type]

    with pytest.raises(ToolError, match="turned off"):
        await ListTasks().execute(off, {})
    assert ScheduleTask.requires == frozenset({CAP_SCHEDULER})


async def test_pause_and_resume_through_the_tool(store) -> None:
    admin, session = await _admin(store)
    ctx = _ctx(admin, session)
    await ScheduleTask().execute(ctx, {"name": "poll", "prompt": "p", "schedule": "every 1h"})

    paused = await PauseTask().execute(ctx, {"task": "poll"})
    resumed = await PauseTask().execute(ctx, {"task": "poll", "resume": True})

    assert paused["paused"] is True and paused["state"] == STATE_PAUSED
    assert resumed["paused"] is False and resumed["state"] == STATE_IDLE


async def test_a_memoryless_task_is_created_in_prompt_mode(store) -> None:
    admin, session = await _admin(store)

    result = await ScheduleTask().execute(
        _ctx(admin, session),
        {"name": "poll", "prompt": "check the deploy", "schedule": "every 30m",
         "mode": MODE_PROMPT},
    )

    assert result["mode"] == MODE_PROMPT


async def test_listing_through_the_tool_reports_the_next_run(store) -> None:
    admin, session = await _admin(store)
    await ScheduleTask().execute(
        _ctx(admin, session), {"name": "poll", "prompt": "p", "schedule": "every 1h"}
    )

    listed = await ListTasks().execute(_ctx(admin, session), {})

    assert listed["tasks"][0]["next_run"] == "2026-08-07 11:00 (UTC)"
    assert listed["tasks"][0]["next_run"] != ""


async def test_an_unknown_zone_is_refused_before_the_task_exists(store) -> None:
    admin, session = await _admin(store)

    with pytest.raises(ToolError, match="unknown timezone"):
        await ScheduleTask().execute(
            _ctx(admin, session),
            {"name": "x", "prompt": "y", "schedule": "every 1h", "timezone": "Mars/Olympus"},
        )
    assert await admin.list_tasks("assistant") == []


# -- whose tasks ---------------------------------------------------------------

async def test_the_tools_act_in_their_own_conversation_as_the_turns_person(store) -> None:
    """The person a task is for is the turn's, not whoever last wrote in the
    conversation; the tools list and touch this conversation's tasks only."""
    admin, session = await _admin(store)
    await store.get_or_create("assistant", "ch1", "dm1", KIND_DM, user_id="u9")  # somebody else wrote since
    created = await ScheduleTask().execute(
        _ctx(admin, session, user_id="u1"), {"name": "mine", "prompt": "p", "schedule": "every 1h"},
    )
    stored = await store.get_task(created["id"])
    assert stored is not None and stored.created_by == "u1"
    other, _ = await store.get_or_create("assistant", "ch2", "dm2", KIND_DM, user_id="u2")
    await admin.schedule("assistant", other.runtime_session_id, name="theirs", prompt="p", schedule="every 1h")

    listed = await ListTasks().execute(_ctx(admin, session), {})
    assert [t["name"] for t in listed["tasks"]] == ["mine"]
    with pytest.raises(ToolError, match="no task"):
        await CancelTask().execute(_ctx(admin, session), {"task": "theirs"})
    with pytest.raises(ToolError, match="not from a conversation"):
        await ListTasks().execute(_ctx(admin, session, conversation_id=""), {})
