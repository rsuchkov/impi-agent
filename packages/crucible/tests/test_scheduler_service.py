# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The ticker, on a clock we control and a real store.

Everything here is about the four decisions a tick can make and the accounting
that follows them, because that is where a scheduler is trusted or isn't.
"""

import asyncio
import contextlib
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.engine_turn import ConversationBusy, DispatchError, TurnResult
from crucible.ports.replica import ConversationOwner, Replica
from crucible.scheduler.health import ALIVE, NEVER, STALE, liveness
from crucible.scheduler.service import Scheduler
from crucible.scheduler.triggers import parse_trigger, to_iso
from crucible.store.base import (
    MODE_PROMPT,
    MODE_TURN,
    NOTIFY_ALWAYS,
    NOTIFY_FAILURES,
    NOTIFY_NEVER,
    ON_MISSED_RUN,
    ON_MISSED_SKIP,
    RUN_BUSY,
    RUN_CANCELLED,
    RUN_DEADLINE,
    RUN_EMPTY,
    RUN_ERROR,
    RUN_INTERRUPTED,
    RUN_MISSED,
    RUN_NO_AGENT,
    RUN_OK,
    RUN_OVERLAP,
    RUN_RUNNING,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_RUNNING,
    TRIGGERED_CATCHUP,
    TRIGGERED_SCHEDULE,
    TaskRecord,
    TaskRunRecord,
)
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.waiting import wait_until

START = datetime(2026, 8, 8, 9, 0, tzinfo=timezone.utc)


def iso(moment: datetime) -> str:
    """to_iso for a moment we know exists (its None is "no next run")."""
    stamp = to_iso(moment)
    assert stamp is not None
    return stamp


class Clock:
    """A hand-wound clock: the scheduler never reads the wall."""

    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta) -> None:
        self.now += timedelta(**delta)


class FakeDispatcher:
    def __init__(self, outcome=TurnOutcome.REPLIED, error: Exception | None = None) -> None:
        self.requests: list = []
        self.outcome = outcome
        self.error = error
        self.gate: asyncio.Event | None = None

    async def run_turn(self, request) -> TurnResult:
        self.requests.append(request)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return TurnResult(self.outcome)


class FakePrompts:
    def __init__(self, text: str = "the digest") -> None:
        self.calls: list[tuple[str, str]] = []
        self.text = text
        self.error: Exception | None = None

    async def run_prompt(self, agent: str, text: str):
        self.calls.append((agent, text))
        if self.error is not None:
            raise self.error
        return type("Result", (), {"text": self.text, "tool_calls": []})()


class FakeNotifier:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str]] = []  # (agent, text), either verb
        self.about: list[tuple[str, str, str]] = []  # (task id, task state, run status) announce was handed

    async def deliver(self, agent, *, channel_id, conversation_id, kind, text) -> None:
        self.posts.append((agent, text))

    async def announce(self, agent, *, channel_id, conversation_id, kind, text, task, run) -> None:
        self.posts.append((agent, text))
        self.about.append((task.id, task.state, run.status))


def _task(clock: Clock, **over) -> TaskRecord:
    spec = over.pop("spec", "every 15m")
    trigger = parse_trigger(spec, now=clock.now)
    first = over.pop("next_run_at", iso(clock.now))
    base = dict(
        id="tsk_1", agent="assistant", name="digest", channel_id="ch1",
        conversation_id="dm1", kind="dm", mode=MODE_TURN, prompt="summarize my inbox",
        trigger_kind=trigger.kind, trigger_spec=trigger.spec,
        interval_s=trigger.interval_s, cron_expr=trigger.cron_expr,
        timezone=trigger.timezone, anchor_at=iso(trigger.anchor_at),
        next_run_at=first, due_at=first, jitter_s=0, state=STATE_IDLE,
        claim_owner="", claim_at="", lease_until="", on_missed=ON_MISSED_RUN,
        notify=NOTIFY_FAILURES, deadline_s=0, created_by="u1",
        created_by_username="roman", created_at=iso(clock.now),
        updated_at=iso(clock.now), last_run_at="", last_status="",
        run_count=0, miss_count=0, consecutive_failures=0,
    )
    base.update(over)
    return TaskRecord(**base)  # type: ignore[arg-type]


def _scheduler(store, clock, **over) -> tuple[Scheduler, dict[str, Any]]:
    # The collaborators come back with the scheduler so a test can assert on
    # what they were asked to do; Any because they are a mixed bag of fakes.
    kwargs: dict[str, Any] = dict(
        dispatcher=FakeDispatcher(), prompts=FakePrompts(), notifier=FakeNotifier(),
        tick_s=20.0, startup_grace_s=0.0, run_deadline_s=900.0, max_concurrent=2,
        max_failures=5, clock=clock,
    )
    kwargs.update(over)
    return Scheduler(store, **kwargs), kwargs  # type: ignore[arg-type]


async def _settle() -> None:
    """Wait for the spawned run tasks to finish before asserting on the store.

    Counting event-loop turns is not enough. A run ends in ``complete_run``,
    which hops to a worker thread, and how many turns that hop takes is a
    property of the machine rather than of the code — under load it takes more
    than any fixed number, and the assertions then read a half-written store.
    So this waits for the tasks themselves.
    """
    deadline = time.monotonic() + 5.0
    while True:
        current = asyncio.current_task()
        pending = [
            task
            for task in asyncio.all_tasks()
            if task is not current and task.get_name().startswith("sched")
        ]
        if not pending:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"{len(pending)} scheduler task(s) never finished")
        await asyncio.wait(pending, timeout=remaining)
    await asyncio.sleep(0)  # let the done-callbacks clear the in-flight map


@pytest.fixture
async def store(tmp_path: Path):
    opened = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    # Made before the test, not inside it: its first use creates the tables,
    # and the loop tests time what runs in a few tens of milliseconds.
    await opened.read_heartbeat()
    yield opened
    await opened.close()


# -- the happy path ------------------------------------------------------------


async def test_a_due_task_runs_and_the_schedule_moves_on(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    request = kw["dispatcher"].requests[0]
    # The task's text is quoted as data — whose task, set when — not put as the
    # person's words; the one-phrase text says what to do with it.
    assert request.agent == "assistant" and request.text == "Scheduled task 'digest' is due: do what it says."
    assert request.event is not None and request.event.text == "summarize my inbox"
    assert request.event.label == f"scheduled task «digest» set by roman at {iso(START)}"
    assert request.task_id == "tsk_1" and request.turn is None  # no hook: the dispatcher's scope, nobody's
    assert request.username == "roman"  # never blank: the envelope would render []
    assert request.message_id.startswith("sched-")
    task = await store.get_task("tsk_1")
    assert task is not None
    assert (task.state, task.last_status, task.run_count) == (STATE_IDLE, RUN_OK, 1)
    assert task.next_run_at == iso(START + timedelta(minutes=15))
    run = (await store.list_runs("tsk_1"))[0]
    assert (run.status, run.trigger, run.coalesced) == (RUN_OK, "schedule", 1)
    assert kw["notifier"].posts == []  # success is quiet


async def test_nothing_is_dispatched_before_its_time(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, next_run_at=iso(START + timedelta(minutes=15))))
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    assert kw["dispatcher"].requests == []


# -- the four decisions --------------------------------------------------------


async def test_a_run_that_outlasts_its_period_is_skipped_not_stacked(store) -> None:
    clock = Clock()
    # As claim_due leaves it: running, with the NEXT occurrence already due.
    await store.create_task(_task(
        clock, state=STATE_RUNNING, claim_owner="sched-x",
        next_run_at=iso(START), due_at=iso(START),
    ))
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    assert kw["dispatcher"].requests == []
    run = (await store.list_runs("tsk_1"))[0]
    assert run.status == RUN_OVERLAP and "previous run" in run.detail
    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_RUNNING  # the live run is untouched


async def test_an_occurrence_past_its_window_is_recorded_missed_and_fast_forwarded(
    store,
) -> None:
    clock = Clock()
    await store.create_task(_task(clock, spec="every 15m"))
    clock.advance(hours=3)  # the engine was down; the window is 7.5 minutes
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    assert kw["dispatcher"].requests == []
    run = (await store.list_runs("tsk_1"))[0]
    assert run.status == RUN_MISSED
    assert "late by 3h00m" in run.detail and "window 7m" in run.detail
    # One row stands for the whole gap: the occurrence itself plus the 12 the
    # outage swallowed.
    assert run.coalesced == 13
    task = await store.get_task("tsk_1")
    assert task is not None and task.next_run_at == iso(START + timedelta(hours=3, minutes=15))
    assert kw["notifier"].posts and "did not run" in kw["notifier"].posts[0][1]


async def test_a_late_occurrence_inside_the_window_runs_once(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, spec="every 1h"))
    clock.advance(minutes=20)  # inside the 30-minute window

    sched, kw = _scheduler(store, clock)
    await sched.tick()
    await _settle()

    assert len(kw["dispatcher"].requests) == 1  # one catch-up, not twenty
    run = (await store.list_runs("tsk_1"))[0]
    assert (run.status, run.trigger) == (RUN_OK, TRIGGERED_CATCHUP)


async def test_a_task_that_asked_not_to_be_caught_up_is_only_reported(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, spec="every 1h", on_missed=ON_MISSED_SKIP))
    clock.advance(minutes=20)  # would be inside the window
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    assert kw["dispatcher"].requests == []
    run = (await store.list_runs("tsk_1"))[0]
    assert (run.status, run.detail) == (RUN_MISSED, "on_missed=skip")


async def test_a_task_that_asked_not_to_be_caught_up_still_runs_on_time(store) -> None:
    # on_missed speaks of a late occurrence only: one seen within a tick of
    # its time is punctual, and a "skip" task that never ran was the bug.
    clock = Clock()
    await store.create_task(_task(clock, spec="every 1h", on_missed=ON_MISSED_SKIP))
    clock.advance(seconds=20)  # within a tick of its time: punctual
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    assert len(kw["dispatcher"].requests) == 1
    run = (await store.list_runs("tsk_1"))[0]
    assert (run.status, run.trigger) == (RUN_OK, TRIGGERED_SCHEDULE)
    task = await store.get_task("tsk_1")
    assert task is not None and task.miss_count == 0


async def test_a_late_task_waits_out_the_startup_grace_then_runs(store) -> None:
    # Gateways may still be logging in; a burst of catch-up the moment the
    # process starts is how a restart turns into a restart loop.
    clock = Clock()
    await store.create_task(_task(clock, spec="every 1h"))
    clock.advance(minutes=20)
    sched, kw = _scheduler(store, clock, startup_grace_s=60.0)

    await sched.tick()
    await _settle()
    assert kw["dispatcher"].requests == []
    assert await store.list_runs("tsk_1") == []  # deferred, not recorded

    clock.advance(seconds=61)
    await sched.tick()
    await _settle()

    assert len(kw["dispatcher"].requests) == 1


async def test_a_punctual_occurrence_fires_during_the_startup_grace(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    sched, kw = _scheduler(store, clock, startup_grace_s=60.0)

    await sched.tick()
    await _settle()

    assert len(kw["dispatcher"].requests) == 1  # punctual work is not delayed


# -- deadlines and failures ----------------------------------------------------


async def test_a_run_past_its_deadline_is_recorded_without_killing_the_turn(
    store,
) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    dispatcher = FakeDispatcher()
    dispatcher.gate = asyncio.Event()
    sched, kw = _scheduler(store, clock, dispatcher=dispatcher, run_deadline_s=0.01)

    await sched.tick()
    await asyncio.sleep(0.05)

    run = (await store.list_runs("tsk_1"))[0]
    assert run.status == RUN_DEADLINE and "still running after" in run.detail
    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_IDLE  # released, not stuck
    # The turn was NOT cancelled: cancelling mid-prompt would leave the runtime
    # session in an unknown state, and the reply still belongs in the thread.
    dispatcher.gate.set()
    await _settle()
    assert len(dispatcher.requests) == 1


async def test_an_agent_that_is_not_live_is_named_as_the_reason(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    dispatcher = FakeDispatcher(error=DispatchError("agent 'assistant' is not running"))
    sched, kw = _scheduler(store, clock, dispatcher=dispatcher)

    await sched.tick()
    await _settle()

    run = (await store.list_runs("tsk_1"))[0]
    assert run.status == RUN_NO_AGENT and "not running" in run.detail
    assert "could not start" in kw["notifier"].posts[0][1]


async def test_a_turn_that_failed_is_not_reported_twice(store) -> None:
    # The flow already posted its own message into that conversation.
    clock = Clock()
    await store.create_task(_task(clock))
    sched, kw = _scheduler(store, clock, dispatcher=FakeDispatcher(TurnOutcome.ERROR))

    await sched.tick()
    await _settle()

    assert (await store.list_runs("tsk_1"))[0].status == RUN_ERROR
    assert kw["notifier"].posts == []


async def test_a_task_that_keeps_failing_is_paused_and_says_so(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, consecutive_failures=2))
    dispatcher = FakeDispatcher(error=DispatchError("gone"))
    sched, kw = _scheduler(store, clock, dispatcher=dispatcher, max_failures=3)

    await sched.tick()
    await _settle()

    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_PAUSED
    notice = kw["notifier"].posts[0][1]
    assert "Paused after 3 failures" in notice
    # The id, so the operator can act on it — but no command: naming one would
    # be this library claiming to know which application is running it.
    assert "tsk_1" in notice and "impi" not in notice


async def test_notify_never_stays_quiet_even_about_failures(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, notify=NOTIFY_NEVER, spec="every 15m"))
    clock.advance(hours=3)
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    assert (await store.list_runs("tsk_1"))[0].status == RUN_MISSED  # still recorded
    assert kw["notifier"].posts == []


async def test_notify_always_confirms_a_good_run(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, notify=NOTIFY_ALWAYS))
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    assert "ran" in kw["notifier"].posts[0][1]


# -- the memoryless mode -------------------------------------------------------


async def test_a_prompt_task_posts_its_own_output(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, mode=MODE_PROMPT))
    prompts = FakePrompts("three PRs are waiting")
    sched, kw = _scheduler(store, clock, prompts=prompts)

    await sched.tick()
    await _settle()

    assert prompts.calls == [("assistant", "summarize my inbox")]
    assert kw["notifier"].posts == [("assistant", "three PRs are waiting")]
    assert (await store.list_runs("tsk_1"))[0].status == RUN_OK


async def test_a_prompt_task_with_nothing_to_say_is_recorded_empty(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, mode=MODE_PROMPT))
    sched, kw = _scheduler(store, clock, prompts=FakePrompts(""))

    await sched.tick()
    await _settle()

    assert (await store.list_runs("tsk_1"))[0].status == RUN_EMPTY
    assert kw["notifier"].posts  # nobody else would have said anything


# -- surviving the engine ------------------------------------------------------


async def test_recovery_reports_what_a_dead_engine_left_behind(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    await store.claim_due(
        task_id="tsk_1", seen_due_at=iso(START), next_run_at=iso(START),
        due_at=iso(START),
        run=TaskRunRecord(
            run_id="run_dead", task_id="tsk_1", agent="assistant",
            scheduled_at=iso(START), started_at=iso(START), finished_at="",
            status=RUN_RUNNING, trigger="schedule", owner="sched-dead", duration_ms=0,
            detail="", reply_chars=0, tool_calls=0, coalesced=1, notified=0,
        ),
        owner="sched-dead", lease_until=iso(START), now=iso(START),
    )
    sched, kw = _scheduler(store, clock)

    await sched.recover()
    await sched.tick()  # the notice is delivered by the ordinary tick
    await _settle()

    dead = next(r for r in await store.list_runs("tsk_1") if r.run_id == "run_dead")
    assert dead.status == RUN_INTERRUPTED
    assert "cut short" in kw["notifier"].posts[0][1]


async def test_stopping_cancels_a_run_and_records_it(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    dispatcher = FakeDispatcher()
    dispatcher.gate = asyncio.Event()
    sched, kw = _scheduler(store, clock, dispatcher=dispatcher)

    await sched.tick()
    await asyncio.sleep(0)
    await sched.stop()
    await _settle()

    assert (await store.list_runs("tsk_1"))[0].status == RUN_CANCELLED


# -- the loop and its heartbeat ------------------------------------------------


async def test_a_failing_tick_is_recorded_and_the_loop_keeps_going(store) -> None:
    clock = Clock()
    sched, kw = _scheduler(store, clock, tick_s=0.01)
    ticks = {"n": 0}
    original = sched.tick

    async def flaky() -> None:
        ticks["n"] += 1
        if ticks["n"] == 1:
            raise RuntimeError("the disk hiccuped")
        await original()

    sched.tick = flaky  # type: ignore[method-assign]
    loop = asyncio.create_task(sched.run())
    # A third tick began, so the second ran whole: the loop did not die on
    # the first failure.
    await wait_until(lambda: ticks["n"] > 2)
    loop.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await loop

    beat = await store.read_heartbeat()
    assert beat is not None and "the disk hiccuped" in beat.last_error


async def test_the_heartbeat_names_the_next_wake_and_reads_alive(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, next_run_at=iso(START + timedelta(minutes=15)),
                                  due_at=iso(START + timedelta(minutes=15))))
    sched, kw = _scheduler(store, clock)

    await sched.tick()

    beat = await store.read_heartbeat()
    assert beat is not None
    assert (beat.next_task_name, beat.tasks_total) == ("digest", 1)
    assert beat.next_wake_at == iso(START + timedelta(minutes=15))
    verdict, detail = liveness(beat, now=clock.now)
    assert verdict == ALIVE and "digest" in detail
    # Read as a moment, not as the ISO string the row stores.
    assert iso(START + timedelta(minutes=15)) not in detail
    assert f"{(START + timedelta(minutes=15)):%Y-%m-%d %H:%M} (UTC)" in detail


async def test_a_scheduler_that_stopped_ticking_reads_stale(store) -> None:
    clock = Clock()
    sched, kw = _scheduler(store, clock, tick_s=20.0)
    await sched.tick()
    beat = await store.read_heartbeat()
    assert beat is not None

    verdict, detail = liveness(beat, now=clock.now + timedelta(minutes=5))

    assert verdict == STALE and "no tick for" in detail


async def test_a_database_no_scheduler_ever_touched_reads_never(store) -> None:
    verdict, _ = liveness(await store.read_heartbeat(), now=START)
    assert verdict == NEVER


async def test_only_so_many_runs_are_started_in_one_tick(store) -> None:
    clock = Clock()
    for i in range(4):
        await store.create_task(_task(clock, id=f"tsk_{i}", name=f"task-{i}"))
    dispatcher = FakeDispatcher()
    dispatcher.gate = asyncio.Event()
    sched, kw = _scheduler(store, clock, dispatcher=dispatcher, max_concurrent=2)

    await sched.tick()
    await asyncio.sleep(0)

    assert len(dispatcher.requests) == 2  # the rest keep their due_at for next tick
    dispatcher.gate.set()
    await _settle()


# --- waking to the moment, not on the grid ------------------------------------
#
# The tick is a ceiling now, not a step: the pass reads one tick ahead and
# reports when the soonest occurrence falls, so the loop can sleep to it. What
# these pin is the line between the two — everything inside the horizon is
# LOOKED at, only what is due is RUN.


async def test_a_pass_reports_when_the_next_occurrence_falls(store) -> None:
    clock = Clock()
    soon = START + timedelta(seconds=3)
    await store.create_task(_task(clock, next_run_at=iso(soon), due_at=iso(soon)))
    sched, kw = _scheduler(store, clock)

    upcoming = await sched.tick()

    assert upcoming == soon
    assert kw["dispatcher"].requests == []  # inside the horizon, but not its time


async def test_a_pass_with_nothing_coming_reports_nothing(store) -> None:
    # Beyond the horizon is the same answer as an empty store: sleep a full tick.
    clock = Clock()
    later = START + timedelta(minutes=15)
    await store.create_task(_task(clock, next_run_at=iso(later), due_at=iso(later)))
    sched, _ = _scheduler(store, clock)

    assert await sched.tick() is None


async def test_an_empty_store_reports_nothing(store) -> None:
    sched, _ = _scheduler(store, Clock())
    assert await sched.tick() is None


async def test_the_soonest_occurrence_is_the_one_reported(store) -> None:
    # due_tasks orders by due_at, so the first future row IS the soonest — the
    # pass stops there rather than reading the rest of the horizon.
    clock = Clock()
    for seconds, name in ((11, "late"), (4, "early")):
        moment = iso(START + timedelta(seconds=seconds))
        await store.create_task(
            _task(clock, id=f"tsk_{name}", name=name, next_run_at=moment, due_at=moment)
        )
    sched, _ = _scheduler(store, clock)

    assert await sched.tick() == START + timedelta(seconds=4)


async def test_due_work_still_runs_and_the_rest_of_the_horizon_is_reported(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, id="tsk_now", name="now"))
    soon = START + timedelta(seconds=5)
    await store.create_task(
        _task(clock, id="tsk_soon", name="soon", next_run_at=iso(soon), due_at=iso(soon))
    )
    sched, kw = _scheduler(store, clock)

    upcoming = await sched.tick()
    await _settle()

    assert len(kw["dispatcher"].requests) == 1  # only the one whose time it is
    assert upcoming == soon


async def test_a_punctual_claim_still_advances_the_schedule(store) -> None:
    """Firing exactly on the second must move the task to its NEXT occurrence.

    `advance_past` picks the successor by the moment it is given, so a claim made
    against a reading before the occurrence would compute the occurrence itself
    as the next one — the schedule would stand still and the unique index on
    (task, occurrence) would refuse every retry after that.
    """
    clock = Clock()
    await store.create_task(_task(clock))  # due exactly now, lateness zero
    sched, kw = _scheduler(store, clock)

    await sched.tick()
    await _settle()

    task = await store.get_task("tsk_1")
    assert task is not None
    assert task.next_run_at == iso(START + timedelta(minutes=15))
    run = (await store.list_runs("tsk_1"))[0]
    assert (run.status, run.trigger) == (RUN_OK, TRIGGERED_SCHEDULE)


async def test_the_next_wake_is_re_read_every_pass(store) -> None:
    """The moment is never carried over: `run-now` moves due_at from another
    process, and a loop holding yesterday's answer would sleep through it."""
    clock = Clock()
    later = START + timedelta(seconds=15)
    await store.create_task(_task(clock, next_run_at=iso(later), due_at=iso(later)))
    sched, kw = _scheduler(store, clock)

    assert await sched.tick() == later

    assert await store.request_run_now("tsk_1", now=iso(clock.now))
    upcoming = await sched.tick()
    await _settle()

    assert upcoming is None  # nothing left ahead — it was run, not scheduled
    assert len(kw["dispatcher"].requests) == 1


def test_the_sleep_is_bounded_by_the_tick_and_by_a_floor() -> None:
    clock = Clock()
    sched, _ = _scheduler(None, clock, tick_s=20.0)  # no store: pure arithmetic

    assert sched._sleep_for(None) == 20.0  # nothing coming: a full tick
    assert sched._sleep_for(START + timedelta(seconds=3)) == 3.0
    # Further off than a tick is capped: the heartbeat's freshness, and the
    # liveness verdict that reads it, are both sized in ticks.
    assert sched._sleep_for(START + timedelta(minutes=5)) == 20.0
    # Already overdue would otherwise spin the loop against the store.
    assert sched._sleep_for(START - timedelta(seconds=30)) == 0.5
    assert sched._sleep_for(START + timedelta(milliseconds=1)) == 0.5


def test_a_tick_shorter_than_the_floor_still_wins() -> None:
    # The cap is the outer bound, so a deliberately tiny tick (tests do this)
    # is never lengthened by the floor.
    sched, _ = _scheduler(None, Clock(), tick_s=0.01)
    assert sched._sleep_for(START + timedelta(seconds=5)) == 0.01


# -- watches: ask, and run a turn only when the answer is yes ------------------


class FakeWatches:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[str, str]] = []

    async def check(self, agent: str, watch_key: str):
        self.asked.append((agent, watch_key))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _watch(clock: Clock, **over) -> TaskRecord:
    from crucible.store.base import MODE_WATCH

    base = dict(
        mode=MODE_WATCH, watch_key="gitlab:pipeline:1234", prompt="tell the person how it went",
        expires_at=iso(clock.now + timedelta(hours=2)),
    )
    base.update(over)
    return _task(clock, **base)


async def test_a_pending_watch_moves_to_the_next_period_and_leaves_no_row(store) -> None:
    from crucible.scheduler.ports import WatchPending

    clock = Clock()
    watches = FakeWatches(WatchPending(), WatchPending())
    scheduler, parts = _scheduler(store, clock, watches=watches)
    await store.create_task(_watch(clock))

    await scheduler.tick()
    await _settle()

    assert watches.asked == [("assistant", "gitlab:pipeline:1234")]
    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_IDLE
    assert task.next_run_at == iso(clock.now + timedelta(minutes=15))  # the next check
    assert await store.list_runs("tsk_1") == []  # a check that found nothing is not history
    assert parts["dispatcher"].requests == []
    clock.advance(minutes=15)
    await scheduler.tick()
    await _settle()
    assert len(watches.asked) == 2 and await store.list_runs("tsk_1") == []


async def test_a_done_watch_runs_one_turn_with_the_report_and_ends(store) -> None:
    from crucible.ports.chat.types import EventReport
    from crucible.ports.turn import TurnScope
    from crucible.scheduler.ports import WatchDone
    from crucible.store.base import STATE_DONE

    clock = Clock()
    report = EventReport(source="gitlab", text="pipeline 1234: success in 4m")
    scope = TurnScope(turn_id="", attributes={"pipeline": "1234"})
    scheduler, parts = _scheduler(
        store, clock, watches=FakeWatches(WatchDone(report, turn=scope)),
    )
    await store.create_task(_watch(clock))

    await scheduler.tick()
    await _settle()

    (request,) = parts["dispatcher"].requests
    assert request.event == report and request.turn is scope
    assert request.text == "tell the person how it went"
    assert request.agent == "assistant" and request.conversation_id == "dm1"
    assert request.user_id == "u1" and request.username == "roman"
    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_DONE and task.next_run_at is None
    (run,) = await store.list_runs("tsk_1")
    assert run.status == RUN_OK and run.finished_at
    clock.advance(minutes=15)
    await scheduler.tick()  # nothing is due any more
    assert len(parts["dispatcher"].requests) == 1


async def test_a_gone_watch_ends_with_a_row_and_no_turn(store) -> None:
    from crucible.scheduler.ports import WatchGone
    from crucible.store.base import RUN_GONE, STATE_DONE

    clock = Clock()
    scheduler, parts = _scheduler(
        store, clock, watches=FakeWatches(WatchGone("the person left the project")),
    )
    await store.create_task(_watch(clock))

    await scheduler.tick()
    await _settle()

    assert parts["dispatcher"].requests == []
    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_DONE and task.next_run_at is None
    assert task.consecutive_failures == 0  # ending is not failing
    (run,) = await store.list_runs("tsk_1")
    assert run.status == RUN_GONE and run.detail == "the person left the project"
    assert parts["notifier"].posts == [("assistant", "⏰ Watch «digest» ended: the person left the project.")]


async def test_an_expired_watch_runs_a_turn_saying_nothing_happened(store) -> None:
    from crucible.scheduler.ports import WatchPending
    from crucible.scheduler.service import SCHEDULER_SOURCE
    from crucible.store.base import STATE_DONE

    clock = Clock()
    watches = FakeWatches(WatchPending())
    scheduler, parts = _scheduler(store, clock, watches=watches)
    await store.create_task(_watch(clock, expires_at=iso(clock.now + timedelta(minutes=10))))

    await scheduler.tick()
    await _settle()
    assert parts["dispatcher"].requests == []  # still within the wait
    clock.advance(minutes=15)
    await scheduler.tick()
    await _settle()

    (request,) = parts["dispatcher"].requests
    assert request.event is not None and request.event.source == SCHEDULER_SOURCE
    assert "gitlab:pipeline:1234" in request.event.text and "ended" in request.event.text
    assert watches.asked == [("assistant", "gitlab:pipeline:1234")]  # not asked once expired
    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_DONE


async def test_a_watch_with_nobody_to_ask_ends_at_once_and_a_failing_hook_is_asked_again(
    store,
) -> None:
    from crucible.scheduler.ports import WatchPending
    from crucible.store.base import RUN_GONE, STATE_DONE

    clock = Clock()
    scheduler, parts = _scheduler(store, clock)  # no watches=
    await store.create_task(_watch(clock))
    await scheduler.tick()
    await _settle()
    (run,) = await store.list_runs("tsk_1")
    assert run.status == RUN_GONE and "no watch hook" in run.detail
    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_DONE

    watches = FakeWatches(RuntimeError("gitlab is down"), WatchPending())
    scheduler, parts = _scheduler(store, clock, watches=watches)
    await store.create_task(_watch(clock, id="tsk_2", name="other"))
    await scheduler.tick()
    await _settle()
    task = await store.get_task("tsk_2")
    assert task is not None and task.state == STATE_IDLE  # asked again next period
    assert task.next_run_at == iso(clock.now + timedelta(minutes=15))
    assert await store.list_runs("tsk_2") == []
    assert "gitlab is down" in scheduler._last_error


async def test_a_watch_hook_that_never_answers_does_not_stop_the_ticker(store, monkeypatch) -> None:
    """The ticker asks its due tasks one after another: a hook that hangs
    would hold every task on the engine. It is given a bounded wait and the
    watch is asked again next period."""
    from crucible.scheduler import service

    monkeypatch.setattr(service, "WATCH_CHECK_TIMEOUT_S", 0.05)

    class Hanging:
        async def check(self, agent: str, watch_key: str):
            await asyncio.Event().wait()

    clock = Clock()
    scheduler, parts = _scheduler(store, clock, watches=Hanging())
    await store.create_task(_watch(clock))
    await store.create_task(_task(clock, id="tsk_2", name="digest-2", conversation_id="dm2"))

    await asyncio.wait_for(scheduler.tick(), 2.0)
    await _settle()

    watch = await store.get_task("tsk_1")
    assert watch is not None and watch.state == STATE_IDLE
    assert watch.next_run_at == iso(clock.now + timedelta(minutes=15))  # asked again next period
    assert "TimeoutError" in scheduler._last_error
    assert [r.agent for r in parts["dispatcher"].requests] == ["assistant"]  # the other task ran


async def test_an_answer_the_length_limit_ended_is_still_a_run_that_worked(store) -> None:
    # The answer was posted and the notice said why it stops there; the run is
    # not an error, and the scheduler does not report it a second time.
    clock = Clock()
    await store.create_task(_task(clock))
    sched, kw = _scheduler(store, clock, dispatcher=FakeDispatcher(TurnOutcome.TRUNCATED))

    await sched.tick()
    await _settle()

    assert (await store.list_runs("tsk_1"))[0].status == RUN_OK
    assert kw["notifier"].posts == []


class _Telemetry:
    def __init__(self) -> None:
        self.events: list = []

    def record(self, event) -> None:
        self.events.append(event)


async def test_every_task_run_is_told(store) -> None:
    from crucible.ports.telemetry import TaskRan

    clock = Clock()
    await store.create_task(_task(clock))
    telemetry = _Telemetry()
    sched, _ = _scheduler(store, clock, telemetry=telemetry)
    await sched.tick()
    await _settle()
    (ran,) = [e for e in telemetry.events if isinstance(e, TaskRan)]
    assert (ran.agent, ran.outcome) == ("assistant", RUN_OK) and ran.task and ran.duration_s >= 0


def test_every_turn_outcome_is_recorded_as_a_run_status_and_a_stopped_turn_as_cancelled() -> None:
    from crucible.ports.chat.flow import TurnOutcome
    from crucible.scheduler.service import _STATUS_BY_OUTCOME

    assert set(_STATUS_BY_OUTCOME) == set(TurnOutcome)
    from crucible.scheduler.service import _ENDED, _FLOW_REPORTED
    from crucible.store.base import RUN_STOPPED

    assert _STATUS_BY_OUTCOME[TurnOutcome.STOPPED] == RUN_STOPPED
    assert RUN_STOPPED in _FLOW_REPORTED and RUN_STOPPED in _ENDED  # said by the flow already; not a failure
    from crucible.store.base import RUN_NOT_ADMITTED

    # A turn the application did not admit: nothing ran, the flow said what it
    # could; neither a success nor the engine's failure.
    assert _STATUS_BY_OUTCOME[TurnOutcome.NOT_ADMITTED] == RUN_NOT_ADMITTED
    assert RUN_NOT_ADMITTED in _FLOW_REPORTED and RUN_NOT_ADMITTED in _ENDED


# -- several replicas on one store ---------------------------------------------


class FakeReplicas:
    """The store's registry of replicas, as the scheduler reads it: who is alive."""

    def __init__(self, alive: set[str]) -> None:
        self.alive = alive

    async def claim_conversation(self, agent, conversation, replica, *, take=False) -> ConversationOwner:
        return ConversationOwner(replica=replica)

    async def replica_url(self, replica: str) -> str | None:
        return f"http://{replica}" if replica in self.alive else None


async def test_a_run_is_lost_with_its_replicas_lease_not_with_another_replicas_restart(store) -> None:
    """Replica A runs the task; B starts and ticks beside it: A's run stands
    while A's lease holds, and is closed as interrupted once A is gone."""
    clock = Clock()
    await store.create_task(_task(clock))
    replicas = FakeReplicas({"rep-a", "rep-b"})
    dispatcher = FakeDispatcher()
    dispatcher.gate = asyncio.Event()
    a, _ = _scheduler(store, clock, dispatcher=dispatcher, replica=Replica("rep-a"), replicas=replicas)
    b, kw = _scheduler(store, clock, replica=Replica("rep-b"), replicas=replicas)

    await a.tick()
    await asyncio.sleep(0)
    assert (await store.list_runs("tsk_1"))[0].replica == "rep-a"
    await b.recover()  # B's start: A is alive, its run is nobody's to close
    await b.tick()
    assert (await store.list_runs("tsk_1"))[0].status == RUN_RUNNING

    replicas.alive.discard("rep-a")  # A's lease lapsed
    await b.tick()
    run = (await store.list_runs("tsk_1"))[0]
    assert run.status == RUN_INTERRUPTED and "stopped" in run.detail
    assert "cut short" in kw["notifier"].posts[0][1]
    dispatcher.gate.set()
    await _settle()
    assert (await store.list_runs("tsk_1"))[0].status == RUN_INTERRUPTED  # A's late ok does not undo it


async def test_our_own_run_in_flight_is_never_lost(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    dispatcher = FakeDispatcher()
    dispatcher.gate = asyncio.Event()
    sched, _ = _scheduler(store, clock, dispatcher=dispatcher, replica=Replica("rep-a"), replicas=FakeReplicas(set()))

    await sched.tick()
    await asyncio.sleep(0)
    clock.advance(hours=2)  # whatever the lease says, and whatever the registry says of us
    await sched.tick()  # the next occurrence is skipped as overlap; the run itself stands
    assert (await store.list_runs("tsk_1"))[-1].status == RUN_RUNNING
    dispatcher.gate.set()
    await _settle()
    assert (await store.list_runs("tsk_1"))[-1].status == RUN_OK


async def test_alone_a_run_whose_task_lease_ran_out_is_lost_after_the_start(store) -> None:
    """One process, no registry: at start every run but ours is a previous
    life's; afterwards a run is lost only once its task's lease ran out."""
    clock = Clock()
    await store.create_task(_task(clock))
    await store.claim_due(
        task_id="tsk_1", seen_due_at=iso(START), next_run_at=iso(START + timedelta(minutes=15)),
        due_at=iso(START + timedelta(minutes=15)),
        run=TaskRunRecord(
            run_id="run_other", task_id="tsk_1", agent="assistant", scheduled_at=iso(START),
            started_at=iso(START), finished_at="", status=RUN_RUNNING, trigger="schedule",
            owner="sched-other", duration_ms=0, detail="", reply_chars=0, tool_calls=0, coalesced=1, notified=0,
        ),
        owner="sched-other", lease_until=iso(START + timedelta(hours=1)), now=iso(START),
    )
    sched, _ = _scheduler(store, clock)

    async def other() -> str:
        return next(r.status for r in await store.list_runs("tsk_1") if r.run_id == "run_other")

    await sched.tick()  # not a start: the lease holds, the run stands
    assert await other() == RUN_RUNNING
    clock.advance(hours=1, seconds=1)
    await sched.tick()
    assert await other() == RUN_INTERRUPTED


async def test_a_due_task_runs_only_where_the_application_says_it_is_owned(store) -> None:
    """``owns`` is asked before the claim: a no leaves the task due for another
    replica's tick, untouched; a rule that fails is a no; and a task nobody
    owned for the grace runs wherever it is seen."""
    clock = Clock()
    await store.create_task(_task(clock))
    asked: list[str] = []

    async def owns(task) -> bool:
        asked.append(task.id)
        return False

    sched, kw = _scheduler(store, clock, owns=owns)
    await sched.tick()
    await _settle()
    assert asked == ["tsk_1"] and await store.list_runs("tsk_1") == [] and kw["dispatcher"].requests == []
    task = await store.get_task("tsk_1")
    assert task is not None and task.state == STATE_IDLE and task.next_run_at == iso(START)

    clock.advance(seconds=61)  # past three ticks of twenty: nobody took it
    await sched.tick()
    await _settle()
    assert len(kw["dispatcher"].requests) == 1 and (await store.list_runs("tsk_1"))[0].status == RUN_OK

    async def broken(task) -> bool:
        raise RuntimeError("the registry is down")

    await store.create_task(_task(clock, id="tsk_2", name="other", next_run_at=iso(clock.now)))
    other, kw2 = _scheduler(store, clock, owns=broken)
    await other.tick()
    await _settle()
    assert kw2["dispatcher"].requests == [] and await store.list_runs("tsk_2") == []


async def test_a_busy_conversation_is_tried_again_inside_the_window_and_missed_past_it(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    dispatcher = FakeDispatcher(error=ConversationBusy("a turn is running there"))
    sched, kw = _scheduler(store, clock, dispatcher=dispatcher)

    await sched.tick()
    await _settle()
    run = (await store.list_runs("tsk_1"))[0]
    task = await store.get_task("tsk_1")
    assert task is not None
    assert run.status == RUN_BUSY and "trying again at" in run.detail
    assert (task.state, task.consecutive_failures) == (STATE_IDLE, 0)  # not the task's fault
    assert task.next_run_at == task.due_at == iso(START + timedelta(seconds=20))
    assert kw["notifier"].posts == []  # nothing to say yet

    dispatcher.error = None
    clock.advance(seconds=20)
    await sched.tick()
    await _settle()
    runs = await store.list_runs("tsk_1")
    assert [r.status for r in runs] == [RUN_OK, RUN_BUSY]
    task = await store.get_task("tsk_1")
    assert task is not None and task.next_run_at == iso(START + timedelta(minutes=15))

    # A one-off whose fifteen minutes are nearly spent: another busy is a miss.
    await store.create_task(_task(
        clock, id="tsk_once", name="once", spec="in 1m", next_run_at=iso(clock.now + timedelta(minutes=1)),
    ))
    dispatcher.error = ConversationBusy("still running")
    clock.advance(minutes=15, seconds=50)  # seen late, inside the window, but no retry fits
    await sched.tick()
    await _settle()
    run = (await store.list_runs("tsk_once"))[0]
    assert run.status == RUN_MISSED and "stayed busy" in run.detail
    assert any("did not run" in text for _, text in kw["notifier"].posts)


async def test_two_schedulers_tell_a_notice_once(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock, notify="always"))
    a, kwa = _scheduler(store, clock)
    b, kwb = _scheduler(store, clock)
    await a.tick()
    await _settle()
    await asyncio.gather(b._deliver_notices(), a._deliver_notices(), b._deliver_notices())
    assert len(kwa["notifier"].posts) + len(kwb["notifier"].posts) == 1


async def test_stopping_with_a_drain_lets_a_run_finish(store) -> None:
    clock = Clock()
    await store.create_task(_task(clock))
    dispatcher = FakeDispatcher()
    dispatcher.gate = asyncio.Event()
    sched, _ = _scheduler(store, clock, dispatcher=dispatcher)

    await sched.tick()
    await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.05, dispatcher.gate.set)
    await sched.stop(drain_s=2.0)
    await _settle()
    assert (await store.list_runs("tsk_1"))[0].status == RUN_OK
    # Stopping: a tick takes nothing more.
    await store.create_task(_task(clock, id="tsk_2", name="other"))
    assert await sched.tick() is None and await store.list_runs("tsk_2") == []


# -- the person behind a scheduled turn ---------------------------------------------


class FakeTurnHook:
    def __init__(self, answer) -> None:
        self.answer = answer
        self.asked: list = []

    async def before_turn(self, task):
        self.asked.append(task)
        return self.answer


async def test_the_turn_hook_gives_a_scheduled_turn_its_scope(store) -> None:
    from crucible.ports.turn import TurnScope

    clock = Clock()
    await store.create_task(_task(clock, data="asked_in=1700.1"))
    scope = TurnScope(turn_id="", attributes={"jira_person": "alice"})
    hook = FakeTurnHook(scope)
    sched, kw = _scheduler(store, clock, turn_hook=hook)
    await sched.tick()
    await _settle()
    (request,) = kw["dispatcher"].requests
    assert request.turn is scope and request.task_id == "tsk_1"
    assert hook.asked[0].id == "tsk_1" and hook.asked[0].data == "asked_in=1700.1"


async def test_a_refused_turn_ends_the_task_and_tells_the_person_why(store) -> None:
    from crucible.scheduler.ports import TurnRefused
    from crucible.store.base import RUN_REFUSED, STATE_DONE

    clock = Clock()
    await store.create_task(_task(clock))
    sched, kw = _scheduler(store, clock, turn_hook=FakeTurnHook(TurnRefused("you are no longer in the project group")))
    await sched.tick()
    await _settle()
    assert kw["dispatcher"].requests == []
    task = await store.get_task("tsk_1")
    assert task is not None and (task.state, task.consecutive_failures) == (STATE_DONE, 0)
    (run,) = await store.list_runs("tsk_1")
    assert run.status == RUN_REFUSED
    assert kw["notifier"].posts[0][1] == "⏰ Scheduled task «digest» will not run: you are no longer in the project group"


async def test_a_watch_is_not_asked_of_the_turn_hook(store) -> None:
    from crucible.ports.chat.types import EventReport
    from crucible.scheduler.ports import TurnRefused, WatchDone

    clock = Clock()
    await store.create_task(_watch(clock))
    hook = FakeTurnHook(TurnRefused("never asked"))
    sched, kw = _scheduler(store, clock, turn_hook=hook, watches=FakeWatches(WatchDone(EventReport(source="gitlab", text="done"))))
    await sched.tick()
    await _settle()
    assert hook.asked == [] and len(kw["dispatcher"].requests) == 1


async def test_a_finished_one_shot_is_done_and_pruned_in_time(store) -> None:
    """A one-off that ran — or was missed — is finished, not idle: it no longer
    counts against the limits or holds its name, and goes after the retention."""
    from crucible.store.base import STATE_DONE

    clock = Clock()
    await store.create_task(_task(clock, id="tsk_ran", name="ran", spec="in 1m", next_run_at=iso(clock.now + timedelta(minutes=1))))
    await store.create_task(_task(clock, id="tsk_late", name="late", spec="in 1m", next_run_at=iso(clock.now + timedelta(minutes=1))))
    sched, _ = _scheduler(store, clock, retention_days=1)
    clock.advance(minutes=1)
    await sched.tick()
    await _settle()
    ran = await store.get_task("tsk_ran")
    assert ran is not None and ran.state == STATE_DONE and ran.next_run_at is None
    # The other one: its window passed while nothing ticked.
    await store.create_task(_task(clock, id="tsk_more", name="more", spec="in 1m", next_run_at=iso(clock.now + timedelta(minutes=1))))
    clock.advance(hours=1)
    await sched.tick()
    await _settle()
    late = await store.get_task("tsk_more")
    assert late is not None and late.state == STATE_DONE and late.last_status == RUN_MISSED
    clock.advance(days=2)
    await sched.recover()
    assert await store.get_task("tsk_ran") is None and await store.get_task("tsk_more") is None


async def test_a_busy_window_is_measured_from_the_first_attempt(store) -> None:
    """A retry is the same occurrence again: the window a one-off may still run
    in counts from the attempt that first found the conversation busy, so a
    conversation that stays busy makes it missed — and finished — rather than
    retried forever, each retry starting the window over."""
    from crucible.store.base import STATE_DONE

    clock = Clock()
    await store.create_task(_task(clock, spec="in 1m", next_run_at=iso(clock.now + timedelta(minutes=1))))
    dispatcher = FakeDispatcher(error=ConversationBusy("a turn is running there"))
    sched, kw = _scheduler(store, clock, dispatcher=dispatcher)
    due = clock.now + timedelta(minutes=1)

    clock.advance(minutes=1)
    await sched.tick()
    await _settle()
    task = await store.get_task("tsk_1")
    assert task is not None and task.busy_since == iso(due) and task.state == STATE_IDLE

    clock.advance(seconds=20)
    await sched.tick()
    await _settle()
    task = await store.get_task("tsk_1")
    assert task is not None and task.busy_since == iso(due)  # still the same occurrence
    assert [r.status for r in await store.list_runs("tsk_1")] == [RUN_BUSY, RUN_BUSY]

    # Fifteen minutes from the FIRST attempt: another retry would fall past the window.
    clock.advance(minutes=14, seconds=30)
    await sched.tick()
    await _settle()
    runs = await store.list_runs("tsk_1")
    assert runs[0].status == RUN_MISSED and "stayed busy for 14m" in runs[0].detail
    task = await store.get_task("tsk_1")
    assert task is not None and (task.state, task.busy_since, task.next_run_at) == (STATE_DONE, "", None)
    assert any("did not run" in text for _, text in kw["notifier"].posts)
    # The notice comes with its task and run: the task is done by now, and an
    # application saying this in its own words finds it by nothing else.
    assert kw["notifier"].about == [("tsk_1", STATE_DONE, RUN_MISSED)]


async def test_finished_tasks_are_forgotten_on_the_tick_hourly(store) -> None:
    """Not only at start: a process up for weeks would otherwise keep every
    finished one-off until its next restart."""
    from crucible.store.base import STATE_DONE

    clock = Clock()
    sched, _ = _scheduler(store, clock, retention_days=1)
    await sched.tick()  # the first tick prunes
    await store.create_task(_task(
        clock, id="tsk_old", name="old", state=STATE_DONE, next_run_at=None, due_at=None,
        updated_at=iso(clock.now - timedelta(days=2)),
    ))
    await store.create_task(_task(clock, id="tsk_live", name="live", next_run_at=iso(clock.now + timedelta(hours=3))))
    clock.advance(minutes=30)
    await sched.tick()
    assert await store.get_task("tsk_old") is not None  # not yet the hour
    clock.advance(minutes=31)
    await sched.tick()
    assert await store.get_task("tsk_old") is None and await store.get_task("tsk_live") is not None
    beat = await store.read_heartbeat()
    assert beat is not None and beat.tasks_total == 1


async def test_the_heartbeat_counts_the_tasks_held_not_the_finished(store) -> None:
    from crucible.store.base import STATE_DONE

    clock = Clock()
    await store.create_task(_task(clock, next_run_at=iso(clock.now + timedelta(hours=1))))
    await store.create_task(_task(clock, id="tsk_done", name="done", state=STATE_DONE, next_run_at=None, due_at=None))
    sched, _ = _scheduler(store, clock)
    await sched.tick()
    beat = await store.read_heartbeat()
    assert beat is not None and beat.tasks_total == 1


async def test_a_refusal_for_now_skips_the_occurrence_and_counts_toward_the_pause(store) -> None:
    """A recurring task refused because a system did not answer the check keeps
    its schedule; refused that way again and again, it is paused and says so
    rather than skipping in silence — or ending, as a refusal for good does."""
    from crucible.scheduler.ports import TurnRefused
    from crucible.store.base import RUN_REFUSED, STATE_DONE, STATE_IDLE, STATE_PAUSED

    clock = Clock()
    await store.create_task(_task(clock))
    hook = FakeTurnHook(TurnRefused("Jira did not answer the check", final=False))
    sched, kw = _scheduler(store, clock, turn_hook=hook, max_failures=2)
    await sched.tick()
    await _settle()
    task = await store.get_task("tsk_1")
    assert task is not None and (task.state, task.consecutive_failures) == (STATE_IDLE, 1)
    assert task.next_run_at == iso(START + timedelta(minutes=15))  # the schedule goes on
    (run,) = await store.list_runs("tsk_1")
    assert run.status == RUN_REFUSED and kw["dispatcher"].requests == []
    assert kw["notifier"].posts[0][1] == "⏰ Scheduled task «digest» will not run: Jira did not answer the check"
    clock.advance(minutes=15)
    await sched.tick()
    await _settle()
    task = await store.get_task("tsk_1")
    assert task is not None and (task.state, task.consecutive_failures) == (STATE_PAUSED, 2)
    assert "Paused after 2 failures in a row" in kw["notifier"].posts[-1][1]
    # Refused for good: ended, not a failure — as before.
    await store.create_task(_task(clock, id="tsk_gone", name="gone"))
    hook.answer = TurnRefused("you left the project group")
    await sched.tick()
    await _settle()
    gone = await store.get_task("tsk_gone")
    assert gone is not None and (gone.state, gone.consecutive_failures) == (STATE_DONE, 0)


async def test_a_recurring_occurrence_lost_with_its_engine_runs_again_once_inside_its_window(store) -> None:
    """A weekly report should not wait a week for a restart: the lost occurrence
    runs again, now, as a run of its own, the schedule untouched; a retry lost
    too is not tried again, and a one-off's loss ends it as before."""
    from crucible.store.base import STATE_DONE, TRIGGERED_RETRY

    clock = Clock()
    await store.create_task(_task(clock))
    replicas = FakeReplicas({"rep-a", "rep-b"})
    hung = FakeDispatcher()
    hung.gate = asyncio.Event()
    a, _ = _scheduler(store, clock, dispatcher=hung, replica=Replica("rep-a"), replicas=replicas)
    await a.tick()
    await asyncio.sleep(0)
    # A dies with the run; B notices two minutes later, inside the window.
    replicas.alive.discard("rep-a")
    clock.advance(minutes=2)
    b, kw = _scheduler(store, clock, replica=Replica("rep-b"), replicas=replicas)
    await b.tick()
    hung.gate.set()  # A's late ok: the verdict stands
    await _settle()
    runs = await store.list_runs("tsk_1")
    assert [(r.status, r.trigger) for r in runs] == [(RUN_OK, TRIGGERED_RETRY), (RUN_INTERRUPTED, TRIGGERED_SCHEDULE)]
    assert runs[1].detail == "the engine running it stopped; trying again now"  # the retry's own detail is how it ended
    assert len(kw["dispatcher"].requests) == 1
    task = await store.get_task("tsk_1")
    assert task is not None and task.next_run_at == iso(START + timedelta(minutes=15))  # the schedule as the claim left it
    assert any("cut short" in text and "trying again now" in text for _, text in kw["notifier"].posts)

    # A retry lost too is closed and left: once is once.
    await store.create_task(_task(clock, id="tsk_2", name="twice", next_run_at=iso(clock.now)))
    c_hung = FakeDispatcher()
    c_hung.gate = asyncio.Event()
    replicas.alive.add("rep-c")
    c, _ = _scheduler(store, clock, dispatcher=c_hung, replica=Replica("rep-c"), replicas=replicas)
    await c.tick()
    await asyncio.sleep(0)
    replicas.alive.discard("rep-c")
    clock.advance(minutes=1)
    d_hung = FakeDispatcher()
    d_hung.gate = asyncio.Event()
    replicas.alive.add("rep-d")
    d, _ = _scheduler(store, clock, dispatcher=d_hung, replica=Replica("rep-d"), replicas=replicas)
    await d.tick()  # retries once
    await asyncio.sleep(0)
    c_hung.gate.set()
    assert [r.trigger for r in await store.list_runs("tsk_2")] == [TRIGGERED_RETRY, TRIGGERED_SCHEDULE]
    replicas.alive.discard("rep-d")
    clock.advance(minutes=1)
    e, kwe = _scheduler(store, clock, replica=Replica("rep-e"), replicas=replicas)
    await e.tick()
    d_hung.gate.set()
    await _settle()
    runs2 = await store.list_runs("tsk_2")
    assert [r.status for r in runs2] == [RUN_INTERRUPTED, RUN_INTERRUPTED] and kwe["dispatcher"].requests == []
    assert runs2[0].detail == "the engine running it stopped"

    # A one-off lost is finished, not retried.
    await store.create_task(_task(clock, id="tsk_once", name="once", spec="in 1m", next_run_at=iso(clock.now)))
    f_hung = FakeDispatcher()
    f_hung.gate = asyncio.Event()
    replicas.alive.add("rep-f")
    f, _ = _scheduler(store, clock, dispatcher=f_hung, replica=Replica("rep-f"), replicas=replicas)
    await f.tick()
    await asyncio.sleep(0)
    replicas.alive.discard("rep-f")
    clock.advance(seconds=30)
    g, kwg = _scheduler(store, clock, replica=Replica("rep-g"), replicas=replicas)
    await g.tick()
    f_hung.gate.set()
    await _settle()
    once = await store.get_task("tsk_once")
    assert once is not None and once.state == STATE_DONE and kwg["dispatcher"].requests == []
