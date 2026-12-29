# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tasks, runs and the heartbeat, asked of every backend (crucible/store/base.py).

The claim protocol carries the reliability guarantee, so most of this file is
about what happens when two callers race, when a process dies mid-run, and when
a second process (the CLI container) writes to the same storage. That is also
why the file runs against every backend: a claim that is atomic in one and not
in the other fires an occurrence twice, and nothing else here would notice.
"""

import asyncio
from pathlib import Path

from crucible.store.base import (
    MODE_TURN,
    NOTIFY_FAILURES,
    ON_MISSED_RUN,
    RUN_INTERRUPTED,
    RUN_MISSED,
    RUN_OK,
    RUN_RUNNING,
    STATE_DONE,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_RUNNING,
    SchedulerHeartbeat,
    Store,
    TaskRecord,
    TaskRunRecord,
)
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.sql import legacy_sqlite
from tests.conftest import StoreBackend

T0 = "2026-08-08T09:00:00+00:00"
T1 = "2026-08-08T09:15:00+00:00"
T2 = "2026-08-08T09:30:00+00:00"


def _task(**over) -> TaskRecord:
    base = dict(
        id="tsk_1", agent="assistant", name="digest", channel_id="ch1",
        conversation_id="dm1", kind="dm", mode=MODE_TURN, prompt="summarize",
        trigger_kind="every", trigger_spec="every 15m", interval_s=900, cron_expr="",
        timezone="", anchor_at=T0, next_run_at=T0, due_at=T0, jitter_s=0,
        state=STATE_IDLE, claim_owner="", claim_at="", lease_until="",
        on_missed=ON_MISSED_RUN, notify=NOTIFY_FAILURES, deadline_s=0,
        created_by="u1", created_by_username="roman", created_at=T0, updated_at=T0,
        last_run_at="", last_status="", run_count=0, miss_count=0,
        consecutive_failures=0,
    )
    base.update(over)
    return TaskRecord(**base)  # type: ignore[arg-type]


def _run(**over) -> TaskRunRecord:
    base = dict(
        run_id="run_1", task_id="tsk_1", agent="assistant", scheduled_at=T0,
        started_at=T0, finished_at="", status=RUN_RUNNING, trigger="schedule",
        owner="sched-a", duration_ms=0, detail="", reply_chars=0, tool_calls=0,
        coalesced=1, notified=0,
    )
    base.update(over)
    return TaskRunRecord(**base)  # type: ignore[arg-type]


async def test_a_task_round_trips_with_every_field(store: Store) -> None:
    await store.create_task(_task())
    assert await store.get_task("tsk_1") == _task()
    assert await store.find_task("assistant", "digest") == _task()


async def test_a_claim_fires_an_occurrence_exactly_once(store: Store) -> None:
    await store.create_task(_task())
    args = dict(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                owner="sched-a", lease_until=T2, now=T0)

    first = await store.claim_due(run=_run(), **args)  # type: ignore[arg-type]
    second = await store.claim_due(run=_run(run_id="run_2"), **args)  # type: ignore[arg-type]

    assert first is not None and second is None  # the CAS token moved
    task = await store.get_task("tsk_1")
    assert task is not None
    assert (task.state, task.claim_owner, task.run_count) == (STATE_RUNNING, "sched-a", 1)
    # The schedule advanced in the SAME transaction as the claim, so a crash
    # an instant later cannot re-fire this occurrence.
    assert (task.next_run_at, task.due_at) == (T1, T1)
    assert len(await store.list_runs("tsk_1")) == 1


async def test_the_same_occurrence_cannot_be_written_twice(store: Store) -> None:
    # Belt and braces behind the CAS: UNIQUE (task_id, scheduled_at).
    await store.create_task(_task())
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(), owner="sched-a", lease_until=T2, now=T0)
    await store.complete_run(run_id="run_1", task_id="tsk_1", status=RUN_OK,
                             finished_at=T0, duration_ms=5)
    # Rewind the schedule by hand (as a buggy caller might) and re-claim.
    await store.reschedule("tsk_1", next_run_at=T0, due_at=T0, now=T0)

    again = await store.claim_due(
        task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
        run=_run(run_id="run_dup"), owner="sched-a", lease_until=T2, now=T0,
    )

    assert again is None
    assert [r.run_id for r in await store.list_runs("tsk_1")] == ["run_1"]


async def test_only_one_of_many_racing_claims_wins(stores: StoreBackend) -> None:
    """The guarantee the whole protocol exists for, put under real concurrency.

    Every other claim test calls twice in a row, which any implementation
    survives. Here eight callers on their own connections go for the same
    occurrence at once — the shape a scaled-out deployment actually has, and the
    one where a compare-and-swap that is not atomic finally shows it.
    """
    setup = stores.open()
    await setup.create_task(_task())
    await setup.close()

    async def claim(n: int):
        store = stores.open()
        try:
            return await store.claim_due(
                task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                run=_run(run_id=f"run_{n}", owner=f"sched-{n}"),
                owner=f"sched-{n}", lease_until=T2, now=T0,
            )
        finally:
            await store.close()

    results = await asyncio.gather(*(claim(n) for n in range(8)))

    winners = [r for r in results if r is not None]
    assert len(winners) == 1

    check = stores.open()
    try:
        # And the winner is the one the records agree on: exactly one run was
        # opened, and the task is leased to whoever opened it.
        runs = await check.list_runs("tsk_1")
        assert [r.run_id for r in runs] == [winners[0].run_id]
        task = await check.get_task("tsk_1")
        assert task is not None
        assert (task.state, task.run_count) == (STATE_RUNNING, 1)
        assert task.claim_owner == winners[0].owner
    finally:
        await check.close()


async def test_a_lost_claim_leaves_the_store_usable(store: Store) -> None:
    # The loser of a race writes nothing and gets out of the way. A backend that
    # left its attempt half-applied would hold whatever it locked, and the next
    # caller — here, the winner — would be the one to discover it.
    await store.create_task(_task())

    lost = await store.claim_due(
        task_id="tsk_1", seen_due_at="2026-01-01T00:00:00+00:00",  # stale token
        next_run_at=T1, due_at=T1, run=_run(), owner="sched-a", lease_until=T2, now=T0,
    )
    assert lost is None

    won = await store.claim_due(
        task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
        run=_run(run_id="run_2"), owner="sched-b", lease_until=T2, now=T0,
    )
    assert won is not None
    assert [r.run_id for r in await store.list_runs("tsk_1")] == ["run_2"]


async def test_completing_a_run_releases_the_lease_and_counts_the_streak(
    store: Store,
) -> None:
    await store.create_task(_task())
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(), owner="sched-a", lease_until=T2, now=T0)

    await store.complete_run(run_id="run_1", task_id="tsk_1", status="error",
                             finished_at=T1, duration_ms=120, detail="boom", failed=True)

    task = await store.get_task("tsk_1")
    assert task is not None
    assert (task.state, task.claim_owner, task.lease_until) == (STATE_IDLE, "", "")
    assert (task.last_status, task.consecutive_failures) == ("error", 1)
    run = (await store.list_runs("tsk_1"))[0]
    assert (run.status, run.detail, run.duration_ms) == ("error", "boom", 120)


async def test_a_success_clears_the_failure_streak(store: Store) -> None:
    await store.create_task(_task(consecutive_failures=4))
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(), owner="sched-a", lease_until=T2, now=T0)

    await store.complete_run(run_id="run_1", task_id="tsk_1", status=RUN_OK,
                             finished_at=T1, duration_ms=10, reply_chars=42)

    task = await store.get_task("tsk_1")
    assert task is not None and task.consecutive_failures == 0


async def test_a_skip_advances_the_schedule_without_taking_a_lease(store: Store) -> None:
    await store.create_task(_task())

    wrote = await store.record_skip(
        task_id="tsk_1", seen_due_at=T0,
        run=_run(status=RUN_MISSED, started_at="", finished_at=T1,
                 detail="late by 3:00:00 (grace 2:00:00)", coalesced=12),
        next_run_at=T1, due_at=T1, now=T1,
    )

    assert wrote
    task = await store.get_task("tsk_1")
    assert task is not None
    assert (task.state, task.claim_owner) == (STATE_IDLE, "")  # nothing was claimed
    assert (task.miss_count, task.last_status, task.next_run_at) == (1, RUN_MISSED, T1)
    run = (await store.list_runs("tsk_1"))[0]
    assert (run.status, run.coalesced, run.started_at) == (RUN_MISSED, 12, "")


async def test_a_run_found_lost_is_closed_as_interrupted(store: Store) -> None:
    """The scheduler reads what is running and decides what is lost; the store
    closes the run it names — once, counting a failure and releasing the task."""
    await store.create_task(_task())
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(replica="rep-dead"), owner="sched-dead", lease_until=T2, now=T0)
    assert [(r.run_id, r.replica) for r in await store.running_runs()] == [("run_1", "rep-dead")]

    assert await store.interrupt_run("run_1", now=T2, detail="the engine running it stopped") is True
    run = (await store.list_runs("tsk_1"))[0]
    assert run.status == RUN_INTERRUPTED and run.finished_at == T2 and run.detail == "the engine running it stopped"
    task = await store.get_task("tsk_1")
    assert task is not None and (task.state, task.claim_owner, task.consecutive_failures) == (STATE_IDLE, "", 1)
    assert await store.running_runs() == []
    assert await store.interrupt_run("run_1", now=T2, detail="again") is False  # closed already


async def test_a_run_that_finished_first_is_not_interrupted(store: Store) -> None:
    await store.create_task(_task())
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(), owner="sched-a", lease_until=T2, now=T0)
    await store.complete_run(run_id="run_1", task_id="tsk_1", status=RUN_OK, finished_at=T1, duration_ms=1)

    assert await store.interrupt_run("run_1", now=T2, detail="lost") is False
    assert (await store.list_runs("tsk_1"))[0].status == RUN_OK


async def test_a_late_completion_cannot_overwrite_an_interrupted_verdict(
    store: Store,
) -> None:
    await store.create_task(_task())
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(), owner="sched-dead", lease_until=T2, now=T0)
    await store.interrupt_run("run_1", now=T2, detail="lost")

    await store.complete_run(run_id="run_1", task_id="tsk_1", status=RUN_OK,
                             finished_at=T2, duration_ms=1)

    assert (await store.list_runs("tsk_1"))[0].status == RUN_INTERRUPTED


async def test_due_tasks_ignores_a_finished_or_paused_schedule(store: Store) -> None:
    await store.create_task(_task(id="tsk_due"))
    # NULL, not '': an empty string sorts before every timestamp and would
    # make a finished task permanently due.
    await store.create_task(_task(id="tsk_done", name="done", next_run_at=None,
                                  due_at=None, state="done"))
    await store.create_task(_task(id="tsk_paused", name="paused", state=STATE_PAUSED))

    due = await store.due_tasks(T1)

    assert [t.id for t in due] == ["tsk_due"]


async def test_pausing_clears_the_schedule_and_resuming_restores_it(store: Store) -> None:
    await store.create_task(_task())

    assert await store.set_paused("tsk_1", True, now=T0)
    paused = await store.get_task("tsk_1")
    assert paused is not None
    assert (paused.state, paused.next_run_at, paused.due_at) == (STATE_PAUSED, None, None)
    assert await store.due_tasks(T2) == []

    assert await store.set_paused("tsk_1", False, now=T1, next_run_at=T2, due_at=T2)
    resumed = await store.get_task("tsk_1")
    assert resumed is not None
    assert (resumed.state, resumed.next_run_at) == (STATE_IDLE, T2)


async def test_a_running_task_cannot_be_paused_out_from_under_its_run(
    store: Store,
) -> None:
    await store.create_task(_task())
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(), owner="sched-a", lease_until=T2, now=T0)

    assert not await store.set_paused("tsk_1", True, now=T1)


async def test_run_now_only_moves_the_schedule_forward(store: Store) -> None:
    # The CLI runs in another container with no gateways: it asks, the engine acts.
    await store.create_task(_task(next_run_at=T2, due_at=T2))

    assert await store.request_run_now("tsk_1", now=T0)

    task = await store.get_task("tsk_1")
    assert task is not None and task.due_at == T0
    assert [t.id for t in await store.due_tasks(T0)] == ["tsk_1"]


async def test_peek_next_names_the_task_the_scheduler_wakes_for(store: Store) -> None:
    await store.create_task(_task(id="tsk_late", name="late", next_run_at=T2, due_at=T2))
    await store.create_task(_task(id="tsk_soon", name="soon", next_run_at=T1, due_at=T1))

    nxt = await store.peek_next()

    assert nxt is not None and (nxt.id, nxt.name) == ("tsk_soon", "soon")


async def test_a_finished_run_waits_to_be_notified_exactly_once(store: Store) -> None:
    await store.create_task(_task())
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(), owner="sched-a", lease_until=T2, now=T0)
    assert await store.unnotified_runs() == []  # still running: nothing to say yet

    await store.complete_run(run_id="run_1", task_id="tsk_1", status="error",
                             finished_at=T1, duration_ms=1, failed=True)

    assert [r.run_id for r in await store.unnotified_runs()] == ["run_1"]
    # The telling is claimed once: a second scheduler on the same tick gets no.
    assert await store.claim_notice("run_1") is True
    assert await store.claim_notice("run_1") is False
    assert await store.unnotified_runs() == []
    # A claim given back (the saying failed) is there to take again.
    await store.unclaim_notice("run_1")
    assert [r.run_id for r in await store.unnotified_runs()] == ["run_1"]
    assert await store.claim_notice("run_1") is True


async def test_history_is_pruned_but_the_recent_runs_survive(store: Store) -> None:
    await store.create_task(_task())
    for i in range(10):
        await store.claim_due(
            task_id="tsk_1", seen_due_at=T0 if i == 0 else f"2026-08-08T10:{i:02d}:00+00:00",
            next_run_at=f"2026-08-08T10:{i + 1:02d}:00+00:00",
            due_at=f"2026-08-08T10:{i + 1:02d}:00+00:00",
            run=_run(run_id=f"run_{i}", scheduled_at=f"2026-08-08T0{i}:00:00+00:00"),
            owner="sched-a", lease_until=T2, now=T0,
        )
        await store.complete_run(run_id=f"run_{i}", task_id="tsk_1", status=RUN_OK,
                                 finished_at=f"2026-08-08T0{i}:05:00+00:00", duration_ms=1)

    removed = await store.prune_runs(keep_per_task=3, before="2026-09-01T00:00:00+00:00")

    assert removed == 7
    assert len(await store.list_runs("tsk_1")) == 3


async def test_the_heartbeat_is_one_row_that_keeps_being_overwritten(store: Store) -> None:
    assert await store.read_heartbeat() is None  # never ticked

    beat = SchedulerHeartbeat(
        scheduler_id="sched-a", pid=42, version="0.7.1", started_at=T0,
        last_tick_at=T0, tick_seq=1, interval_s=20.0, next_wake_at=T1,
        next_task_id="tsk_1", next_task_name="digest", running_count=0,
        tasks_total=1, last_error="", last_error_at="",
    )
    await store.write_heartbeat(beat)
    await store.write_heartbeat(
        SchedulerHeartbeat(**{**beat.__dict__, "tick_seq": 2, "last_tick_at": T1})
    )

    # The second tick overwrote the first rather than joining it: a reader asks
    # for THE heartbeat, so a backend that appended would answer with a stale one.
    stored = await store.read_heartbeat()
    assert stored is not None and (stored.tick_seq, stored.last_tick_at) == (2, T1)


async def test_a_second_process_sees_and_writes_the_same_tasks(
    stores: StoreBackend,
) -> None:
    # The CLI opens the same storage from its own container: it asks for a run,
    # and the engine — a different process, its own connection — has to see it.
    engine = stores.open()
    cli = stores.open()
    try:
        await engine.create_task(_task())

        assert await cli.get_task("tsk_1") is not None
        assert await cli.request_run_now("tsk_1", now=T0)
        task = await engine.get_task("tsk_1")
        assert task is not None and task.due_at == T0
    finally:
        await cli.close()
        await engine.close()


async def test_tasks_made_in_the_same_second_still_have_one_stable_order(
    store: Store,
) -> None:
    # created_at is second-resolution, so ties are common; a paged view built on
    # an unstable order shows a row twice or loses it.
    for name in ("gamma", "alpha", "beta"):
        await store.create_task(_task(id=f"tsk_{name}", name=name, created_at=T0))

    first = [t.id for t in await store.list_tasks()]
    assert first == sorted(first)
    assert first == [t.id for t in await store.list_tasks()]


async def test_deleting_a_task_takes_its_run_history_with_it(store: Store) -> None:
    await store.create_task(_task())
    await store.claim_due(
        task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
        owner="sched-a", lease_until=T2, now=T0, run=_run(),
    )
    assert await store.list_runs("tsk_1")

    assert await store.delete_task("tsk_1") is not None

    # Nothing can reach a run whose task is gone — every reader looks the
    # task up first — so leaving the rows would only grow the file.
    assert await store.list_runs("tsk_1") == []
    assert await store.unnotified_runs() == []


async def test_a_watch_round_trips_its_own_fields(store: Store) -> None:
    from crucible.store.base import MODE_WATCH

    watch = _task(id="tsk_w", name="watch", mode=MODE_WATCH, watch_key="gitlab:pipeline:1", expires_at=T2)
    await store.create_task(watch)
    assert await store.get_task("tsk_w") == watch
    plain = await store.get_task("tsk_w")
    assert plain is not None and plain.watch_key == "gitlab:pipeline:1" and plain.expires_at == T2
    # Reads of a task written without them answer the defaults.
    await store.create_task(_task())
    assert (await store.get_task("tsk_1")) == _task()


def test_a_document_written_before_a_field_existed_reads_the_fields_default() -> None:
    # What lets a newer engine read an older collection: the record's default
    # stands in for a field the document never had.
    from crucible.store.mongo.base import from_doc, to_doc

    doc = to_doc(_task())
    del doc["watch_key"], doc["expires_at"]
    doc["_id"] = "tsk_1"  # what the collection adds, ignored on the way back
    record = from_doc(TaskRecord, doc)
    assert record.watch_key == "" and record.expires_at == ""
    assert record == _task()


async def test_a_run_table_from_before_replica_gets_the_column_on_open(tmp_path: Path) -> None:
    """A SQLite file an earlier version made has no ``replica`` on its runs;
    opening the store adds it, and a run reads back whole."""
    path = tmp_path / "old.sqlite"
    legacy_sqlite(path, "ALTER TABLE task_runs DROP COLUMN replica")
    store = SqlStore(sqlite_url(path))
    try:
        await store.create_task(_task())
        await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                              run=_run(replica="rep-a"), owner="sched-a", lease_until=T2, now=T0)
        assert (await store.list_runs("tsk_1"))[0].replica == "rep-a"
    finally:
        await store.close()


async def test_tasks_are_found_by_conversation_and_person(store: Store) -> None:
    await store.create_task(_task(id="tsk_a", name="check", conversation_id="dm1", created_by="u1"))
    await store.create_task(_task(id="tsk_b", name="check", conversation_id="dm2", created_by="u2"))
    found = await store.find_task("assistant", "check", conversation_id="dm2")
    assert found is not None and found.id == "tsk_b"
    assert await store.find_task("assistant", "check", conversation_id="dm3") is None
    anywhere = await store.find_task("assistant", "check")
    assert anywhere is not None and anywhere.id == "tsk_a"  # the oldest, when no conversation is named
    assert [t.id for t in await store.list_tasks("assistant", created_by="u2")] == ["tsk_b"]
    assert [t.id for t in await store.list_tasks("assistant", conversation_id="dm1")] == ["tsk_a"]
    await store.claim_due(task_id="tsk_a", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(task_id="tsk_a"), owner="s", lease_until=T2, now=T0)
    assert await store.delete_tasks("assistant", conversation_id="dm1") == 1
    assert await store.get_task("tsk_a") is None and await store.list_runs("tsk_a") == []
    assert await store.get_task("tsk_b") is not None


async def test_finished_tasks_are_pruned_by_their_last_touch(store: Store) -> None:
    await store.create_task(_task(id="tsk_old", name="old", state=STATE_DONE, updated_at=T0))
    await store.create_task(_task(id="tsk_new", name="new", state=STATE_DONE, updated_at=T2))
    await store.create_task(_task(id="tsk_live", name="live", updated_at=T0))
    assert await store.prune_tasks(done_before=T1) == 1
    assert await store.get_task("tsk_old") is None
    assert await store.get_task("tsk_new") is not None and await store.get_task("tsk_live") is not None


async def test_a_skip_may_end_a_one_shot(store: Store) -> None:
    await store.create_task(_task())
    wrote = await store.record_skip(
        task_id="tsk_1", seen_due_at=T0, run=_run(status=RUN_MISSED, started_at="", finished_at=T1),
        next_run_at=None, due_at=None, now=T1, done=True,
    )
    task = await store.get_task("tsk_1")
    assert wrote and task is not None and task.state == STATE_DONE and task.next_run_at is None


# -- finished tasks ---------------------------------------------------------------


async def test_a_finished_task_holds_neither_its_name_nor_a_place(store: Store) -> None:
    """A done one-off stays listed as history until it is pruned, but the next
    task may take its name and it counts against no limit."""
    await store.create_task(_task(id="tsk_done", state=STATE_DONE, next_run_at=None, due_at=None))
    assert await store.find_task("assistant", "digest") is None
    assert await store.find_task("assistant", "digest", conversation_id="dm1") is None
    assert await store.count_tasks("assistant") == 0
    assert await store.count_tasks("assistant", conversation_id="dm1") == 0

    await store.create_task(_task(id="tsk_again"))  # the same name, in the same conversation
    found = await store.find_task("assistant", "digest", conversation_id="dm1")
    assert found is not None and found.id == "tsk_again"
    assert await store.count_tasks() == 1 and await store.count_tasks("assistant", conversation_id="dm1") == 1
    assert {t.id for t in await store.list_tasks("assistant")} == {"tsk_done", "tsk_again"}  # history stays listed


async def test_an_interrupted_one_shot_is_finished(store: Store) -> None:
    """Its only occurrence was taken: nothing is left to run, so the task is
    done — as it would be had the run ended — rather than idle with no date."""
    await store.create_task(_task(trigger_kind="at", trigger_spec="at 09:00", interval_s=0))
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=None, due_at=None,
                          run=_run(replica="rep-dead"), owner="sched-dead", lease_until=T2, now=T0)

    assert await store.interrupt_run("run_1", now=T2, detail="lost") is True
    task = await store.get_task("tsk_1")
    assert task is not None and (task.state, task.next_run_at, task.last_status) == (STATE_DONE, None, RUN_INTERRUPTED)
    assert await store.find_task("assistant", "digest") is None


async def test_complete_run_keeps_the_occurrence_the_busy_retries_stand_for(store: Store) -> None:
    await store.create_task(_task())
    await store.claim_due(task_id="tsk_1", seen_due_at=T0, next_run_at=T1, due_at=T1,
                          run=_run(), owner="sched-a", lease_until=T2, now=T0)
    await store.complete_run(run_id="run_1", task_id="tsk_1", status="busy", finished_at=T0,
                             duration_ms=1, busy_since=T0)
    task = await store.get_task("tsk_1")
    assert task is not None and task.busy_since == T0

    await store.claim_due(task_id="tsk_1", seen_due_at=T1, next_run_at=T2, due_at=T2,
                          run=_run(run_id="run_2", scheduled_at=T1), owner="sched-a", lease_until=T2, now=T1)
    await store.complete_run(run_id="run_2", task_id="tsk_1", status=RUN_OK, finished_at=T1, duration_ms=1)
    task = await store.get_task("tsk_1")
    assert task is not None and task.busy_since == ""
