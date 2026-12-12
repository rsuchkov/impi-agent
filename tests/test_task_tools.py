"""Scheduling from a turn: the admin service and the tools over it."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from crucible.ports.chat.types import KIND_DM, KIND_THREAD
from crucible.ports.tasks import TaskError
from crucible.scheduler.admin import TaskAdmin
from crucible.scheduler.triggers import JITTER_CAP_S, from_iso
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


# -- creating ------------------------------------------------------------------


async def test_a_new_task_belongs_to_this_conversation_and_previews_its_times(
    store,
) -> None:
    admin, session = await _admin(store, default_timezone=BELGRADE)

    view = await admin.schedule(
        "assistant", session, name="digest", prompt="summarize my inbox",
        schedule="0 9 * * 1-5",
    )

    assert (view.state, view.mode, view.timezone) == (STATE_IDLE, "turn", BELGRADE)
    # The echo that makes a wrong expression obvious now, in the person's zone.
    assert view.upcoming == (
        "2026-08-10 09:00 (Europe/Belgrade)",
        "2026-08-11 09:00 (Europe/Belgrade)",
        "2026-08-12 09:00 (Europe/Belgrade)",
    )
    stored = await store.find_task("assistant", "digest")
    assert stored is not None
    assert (stored.channel_id, stored.conversation_id, stored.kind) == ("ch1", "dm1", KIND_DM)
    assert stored.created_by == "u1"


async def test_a_one_shot_is_scheduled_from_now(store) -> None:
    admin, session = await _admin(store)

    view = await admin.schedule(
        "assistant", session, name="remind", prompt="stand up", schedule="in 90m"
    )

    assert view.next_run == "2026-08-07 11:30 (UTC)"
    assert view.upcoming == ("2026-08-07 11:30 (UTC)",)


async def test_a_recurring_task_gets_a_stable_smear_a_one_shot_does_not(store) -> None:
    admin, session = await _admin(store)

    await admin.schedule("assistant", session, name="poll", prompt="check",
                         schedule="every 1h")
    await admin.schedule("assistant", session, name="once", prompt="ping",
                         schedule="in 2h")

    recurring = await store.find_task("assistant", "poll")
    one_shot = await store.find_task("assistant", "once")
    assert recurring is not None and one_shot is not None
    # The smear rides on due_at from the FIRST occurrence, never on next_run_at:
    # a fleet of daily tasks created in one sitting must not all fire together.
    # How wide it is for a given task is triggers' business — and a legitimate
    # draw is zero, so asserting it is non-zero here only tests the dice. What
    # belongs here is that it is bounded and lands on due_at alone.
    assert 0 <= recurring.jitter_s <= JITTER_CAP_S
    scheduled = from_iso(recurring.next_run_at)
    assert scheduled is not None
    assert from_iso(recurring.due_at) == scheduled + timedelta(seconds=recurring.jitter_s)
    assert one_shot.jitter_s == 0 and one_shot.due_at == one_shot.next_run_at


@pytest.mark.parametrize(
    ("schedule", "match"),
    [
        ("every 5s", "at least 60s"),
        ("cron: nonsense here now", "not a valid"),
        ("yesterday", "could not read"),
    ],
)
async def test_a_schedule_that_cannot_be_read_says_why(store, schedule, match) -> None:
    admin, session = await _admin(store)

    with pytest.raises(TaskError, match=match):
        await admin.schedule("assistant", session, name="x", prompt="y", schedule=schedule)


async def test_a_duplicate_name_is_refused(store) -> None:
    admin, session = await _admin(store)
    await admin.schedule("assistant", session, name="digest", prompt="a", schedule="every 1h")

    with pytest.raises(TaskError, match="already have a task"):
        await admin.schedule("assistant", session, name="digest", prompt="b",
                             schedule="every 2h")


async def test_the_per_agent_limit_holds(store) -> None:
    admin, session = await _admin(store, max_per_agent=2)
    await admin.schedule("assistant", session, name="a", prompt="a", schedule="every 1h")
    await admin.schedule("assistant", session, name="b", prompt="b", schedule="every 1h")

    with pytest.raises(TaskError, match="the limit is 2"):
        await admin.schedule("assistant", session, name="c", prompt="c", schedule="every 1h")


async def test_scheduling_outside_a_conversation_is_refused(store) -> None:
    admin, _ = await _admin(store)

    with pytest.raises(TaskError, match="conversation could not be resolved"):
        await admin.schedule("assistant", "assistant--never-seen", name="x", prompt="y",
                             schedule="every 1h")


async def test_a_thread_task_remembers_it_is_a_thread(store) -> None:
    record, _ = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
    admin = TaskAdmin(store, store, clock=Clock())

    await admin.schedule("assistant", record.runtime_session_id, name="standup",
                         prompt="ask", schedule="every 1d")

    stored = await store.find_task("assistant", "standup")
    assert stored is not None and stored.kind == KIND_THREAD


# -- listing, pausing, cancelling ----------------------------------------------


async def test_pausing_clears_the_schedule_and_resuming_keeps_the_phase(store) -> None:
    admin, session = await _admin(store)
    await admin.schedule("assistant", session, name="poll", prompt="check",
                         schedule="every 1h")
    before = await store.find_task("assistant", "poll")
    assert before is not None

    paused = await admin.set_paused("assistant", "poll", True)
    assert paused.state == STATE_PAUSED
    assert (await store.find_task("assistant", "poll")).next_run_at is None  # type: ignore[union-attr]

    resumed = await admin.set_paused("assistant", "poll", False)

    assert resumed.state == STATE_IDLE
    after = await store.find_task("assistant", "poll")
    assert after is not None and after.next_run_at == before.next_run_at


async def test_a_task_can_be_cancelled_by_name_or_id(store) -> None:
    admin, session = await _admin(store)
    created = await admin.schedule("assistant", session, name="poll", prompt="p",
                                   schedule="every 1h")

    await admin.cancel("assistant", created.id)

    assert await store.find_task("assistant", "poll") is None


async def test_one_agent_cannot_touch_anothers_task(store) -> None:
    admin, session = await _admin(store)
    created = await admin.schedule("assistant", session, name="poll", prompt="p",
                                   schedule="every 1h")

    for act in (admin.cancel("developer", created.id),
                admin.set_paused("developer", created.id, True)):
        with pytest.raises(TaskError, match="no task"):
            await act


async def test_listing_shows_only_this_agents_tasks(store) -> None:
    admin, session = await _admin(store)
    await admin.schedule("assistant", session, name="mine", prompt="p", schedule="every 1h")
    other, _ = await store.get_or_create("developer", "ch2", "dm2", KIND_DM)
    await admin.schedule("developer", other.runtime_session_id, name="theirs", prompt="p",
                         schedule="every 1h")

    assert [v.name for v in await admin.list_tasks("assistant")] == ["mine"]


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


def test_an_interval_task_previews_from_now(store) -> None:
    # A sanity check on the rendering helper itself: no zone means UTC, and the
    # format is the one a person reads, not an ISO instant.
    from crucible.scheduler.admin import local_time

    assert local_time(NOW + timedelta(hours=1), "") == "2026-08-07 11:00 (UTC)"
    assert local_time(None, "UTC") == ""


# -- watches ---------------------------------------------------------------------


async def test_a_watch_is_a_task_that_waits_for_the_application(store) -> None:
    from datetime import timedelta

    from crucible.scheduler.admin import MIN_WATCH_S, WATCH_PROMPT
    from crucible.store.base import MODE_WATCH

    admin, session_id = await _admin(store)
    until = NOW + timedelta(hours=1)

    view = await admin.watch(
        "assistant", session_id, name="pipeline 1234", watch_key="gitlab:pipeline:1234",
        every_s=30, until=until,
    )

    assert view.mode == MODE_WATCH and view.watch_key == "gitlab:pipeline:1234"
    assert view.until.startswith((NOW + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M"))
    assert view.schedule == "every 30s"
    assert view.next_run.startswith((NOW + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M"))
    (task,) = await store.list_tasks("assistant")
    assert task.conversation_id == "dm1" and task.created_by == "u1"
    assert task.prompt == WATCH_PROMPT and task.expires_at == until.isoformat(timespec="seconds")
    assert task.jitter_s == 0

    with pytest.raises(TaskError, match="already have a task called"):
        await admin.watch("assistant", session_id, name="pipeline 1234", watch_key="x",
                          every_s=30, until=until)
    with pytest.raises(TaskError, match=f"every {MIN_WATCH_S}s"):
        await admin.watch("assistant", session_id, name="fast", watch_key="x", every_s=1, until=until)
    with pytest.raises(TaskError, match="already past"):
        await admin.watch("assistant", session_id, name="late", watch_key="x", every_s=30, until=NOW)
    with pytest.raises(TaskError, match="needs a key"):
        await admin.watch("assistant", session_id, name="blank", watch_key="  ", every_s=30, until=until)
    with pytest.raises(TaskError, match="timezone-aware"):
        await admin.watch("assistant", session_id, name="naive", watch_key="x", every_s=30,
                          until=until.replace(tzinfo=None))


async def test_a_person_cannot_schedule_a_watch_by_hand(store) -> None:
    admin, session_id = await _admin(store)
    with pytest.raises(TaskError, match="mode must be one of turn, prompt"):
        await admin.schedule("assistant", session_id, name="w", prompt="p", schedule="every 15m",
                             mode="watch")


# -- whose tasks ---------------------------------------------------------------


async def test_tasks_belong_to_their_conversation_and_their_person(store) -> None:
    """One agent serves many people: a name is unique within a conversation,
    the list and the verbs reach one conversation's or one person's tasks when
    asked to, and the whole agent's when not (the operator's view)."""
    admin, alice = await _admin(store)
    bob_record, _ = await store.get_or_create("assistant", "ch2", "dm2", KIND_DM, user_id="u2")
    bob = bob_record.runtime_session_id
    mine = await admin.schedule("assistant", alice, name="check the pipeline", prompt="p", schedule="every 1h", created_by="u1")
    theirs = await admin.schedule("assistant", bob, name="check the pipeline", prompt="p", schedule="every 1h", created_by="u2")
    with pytest.raises(TaskError, match="in this conversation"):
        await admin.schedule("assistant", alice, name="check the pipeline", prompt="p", schedule="every 1h")

    assert [v.id for v in await admin.list_tasks("assistant", conversation_id="dm1")] == [mine.id]
    assert [v.id for v in await admin.list_tasks("assistant", created_by="u2")] == [theirs.id]
    assert {v.id for v in await admin.list_tasks("assistant")} == {mine.id, theirs.id}
    # By name, the conversation's own; by id, checked against the conversation.
    for act in (
        admin.cancel("assistant", theirs.id, conversation_id="dm1"),
        admin.set_paused("assistant", "check the pipeline", True, created_by="u3"),
    ):
        with pytest.raises(TaskError, match="no task"):
            await act
    paused = await admin.set_paused("assistant", "check the pipeline", True, conversation_id="dm2")
    assert paused.id == theirs.id
    # A reset of the dialog takes the conversation's tasks with it.
    assert await admin.cancel_all("assistant", conversation_id="dm2") == 1
    assert [v.id for v in await admin.list_tasks("assistant")] == [mine.id]


async def test_a_conversation_holds_so_many_tasks(store) -> None:
    admin, session = await _admin(store, max_per_conversation=2)
    for name in ("a", "b"):
        await admin.schedule("assistant", session, name=name, prompt="p", schedule="every 1h")
    with pytest.raises(TaskError, match="this conversation already has 2 tasks"):
        await admin.schedule("assistant", session, name="c", prompt="p", schedule="every 1h")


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


async def test_a_task_carries_the_applications_note(store) -> None:
    admin, _ = await _admin(store)
    view = await admin.schedule_in(
        "assistant", channel_id="ch1", conversation_id="dm1", kind=KIND_DM, name="n", prompt="p",
        schedule="every 1h", created_by="u1", created_by_username="alice", data='{"asked_in": "1700.1"}',
    )
    assert view.data == '{"asked_in": "1700.1"}'
    stored = await store.get_task(view.id)
    assert stored is not None and stored.data == view.data and stored.created_by_username == "alice"


async def test_finished_tasks_hold_neither_a_name_nor_a_place(store) -> None:
    """Somebody who asks for "check the pipeline in 10 minutes" every day is
    not refused tomorrow for today's, and the finished ones fill no limit."""
    from crucible.store.base import STATE_DONE

    admin, session = await _admin(store, max_per_conversation=2)
    for name in ("a", "b"):
        view = await admin.schedule("assistant", session, name=name, prompt="p", schedule="in 1m")
        record = await store.get_task(view.id)
        assert record is not None
        await store.record_skip(
            task_id=view.id, seen_due_at=record.due_at or "", next_run_at=None, due_at=None,
            now=record.created_at, done=True,
            run=_skipped_run(view.id, record.due_at or "", record.created_at),
        )
    for name in ("a", "b"):  # the names again: free, and the finished pair fills no place
        await admin.schedule("assistant", session, name=name, prompt="p", schedule="every 1h")
    with pytest.raises(TaskError, match="this conversation already has 2 tasks"):  # the two held ones
        await admin.schedule("assistant", session, name="c", prompt="p", schedule="every 1h")
    listed = await admin.list_tasks("assistant", conversation_id="dm1")
    assert len(listed) == 4 and {v.state for v in listed} == {STATE_DONE, STATE_IDLE}  # finished ones stay as history


def _skipped_run(task_id: str, scheduled_at: str, finished_at: str):
    from crucible.store.base import RUN_MISSED, TaskRunRecord

    return TaskRunRecord(
        run_id=f"run_{task_id}", task_id=task_id, agent="assistant", scheduled_at=scheduled_at,
        started_at="", finished_at=finished_at, status=RUN_MISSED, trigger="schedule", owner="t",
        duration_ms=0, detail="", reply_chars=0, tool_calls=0, coalesced=1, notified=0,
    )
