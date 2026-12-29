# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Scheduled tasks, their run history and the scheduler's proof of life: the
TaskStore and SchedulerStateStore facets of the relational store.

Two methods are state machines rather than plain writes (``claim_due``,
``record_skip``; ``complete_run`` and ``interrupt_run`` close what they open).
Each is one transaction: a compare-and-swap UPDATE checked by its rowcount,
then the run row. A lost compare-and-swap writes nothing and leaves the block;
a run row whose occurrence is already taken raises out of it, which rolls the
compare-and-swap back with it.

Timestamps are UTC ISO 8601 (seconds), so text order is time order.
``timezone`` is an IANA name, applied only when an occurrence is computed.
``next_run_at``/``due_at`` are NULL — not '' — when there is no further
occurrence: '' compares <= every timestamp and would make a finished task
permanently due.
"""

from collections.abc import Sequence
from dataclasses import asdict, fields
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Column,
    Computed,
    Float,
    Index,
    Integer,
    Table,
    case,
    delete,
    func,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from crucible.store.base import (
    RUN_INTERRUPTED,
    RUN_RUNNING,
    STATE_DONE,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_RUNNING,
    SchedulerHeartbeat,
    TaskRecord,
    TaskRunRecord,
)
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul, lost_race, upsert
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, WORD, metadata

tasks = Table(
    "tasks", metadata,
    Column("id", KEY, primary_key=True),
    Column("agent", KEY, nullable=False),
    Column("name", KEY, nullable=False),
    Column("channel_id", LONG_TEXT, nullable=False),
    Column("conversation_id", KEY, nullable=False),
    Column("kind", LONG_TEXT, nullable=False),
    Column("mode", LONG_TEXT, nullable=False),
    Column("prompt", LONG_TEXT, nullable=False),
    Column("trigger_kind", LONG_TEXT, nullable=False),
    Column("trigger_spec", LONG_TEXT, nullable=False),
    Column("interval_s", Integer, nullable=False, server_default="0"),
    Column("cron_expr", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("timezone", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("anchor_at", LONG_TEXT, nullable=False),
    Column("next_run_at", LONG_TEXT),
    Column("due_at", ISO),
    Column("jitter_s", Integer, nullable=False, server_default="0"),
    Column("state", WORD, nullable=False),
    Column("claim_owner", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("claim_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("lease_until", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("on_missed", LONG_TEXT, nullable=False, server_default=text("('run')")),
    Column("notify", LONG_TEXT, nullable=False, server_default=text("('failures')")),
    Column("deadline_s", Integer, nullable=False, server_default="0"),
    Column("created_by", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("created_by_username", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("created_at", LONG_TEXT, nullable=False),
    Column("updated_at", LONG_TEXT, nullable=False),
    Column("last_run_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("last_status", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("run_count", Integer, nullable=False, server_default="0"),
    Column("miss_count", Integer, nullable=False, server_default="0"),
    Column("consecutive_failures", Integer, nullable=False, server_default="0"),
    Column("watch_key", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("expires_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("data", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("busy_since", LONG_TEXT, nullable=False, server_default=text("('')")),
    # A name is held while the task is: a finished one leaves it for the next.
    # The name while the task is not done, NULL once it is — and NULLs never
    # collide under a unique index, on any of the databases. What a partial
    # unique index says elsewhere, in a form MySQL has too. The database
    # computes it; the store never writes or reads it.
    Column("name_held", KEY, Computed("CASE WHEN state <> 'done' THEN name END", persisted=True)),
    Index("idx_tasks_due", "state", "due_at"),
    Index("uq_tasks_name_held", "agent", "conversation_id", "name_held", unique=True),
)

# One row per occurrence, ever. UNIQUE (task_id, scheduled_at) is the hard
# idempotence guarantee behind the compare-and-swap claim: even with the CAS
# lost, the second insert raises and the second firing is refused.
task_runs = Table(
    "task_runs", metadata,
    Column("run_id", KEY, primary_key=True),
    Column("task_id", KEY, nullable=False),
    Column("agent", LONG_TEXT, nullable=False),
    Column("scheduled_at", ISO, nullable=False),
    Column("started_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("finished_at", ISO, nullable=False, server_default=text("('')")),
    Column("status", LONG_TEXT, nullable=False),
    Column("trigger", LONG_TEXT, nullable=False, server_default=text("('schedule')")),
    Column("owner", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("duration_ms", Integer, nullable=False, server_default="0"),
    Column("detail", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("reply_chars", Integer, nullable=False, server_default="0"),
    Column("tool_calls", Integer, nullable=False, server_default="0"),
    Column("coalesced", Integer, nullable=False, server_default="1"),
    Column("notified", Integer, nullable=False, server_default="0"),
    Column("replica", LONG_TEXT, nullable=False, server_default=text("('')")),
    Index("idx_runs_occurrence", "task_id", "scheduled_at", unique=True),
    Index("idx_runs_pending_notice", "notified", "finished_at"),
)
# A task's history, newest first — the order every reader of it asks for.
Index("idx_runs_task", task_runs.c.task_id, task_runs.c.scheduled_at.desc())

# Exactly one row: the scheduler's own state, so a reader can tell "nothing was
# due" from "the timer is dead".
scheduler_heartbeat = Table(
    "scheduler_heartbeat", metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("scheduler_id", LONG_TEXT, nullable=False),
    Column("pid", Integer, nullable=False),
    Column("version", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("started_at", LONG_TEXT, nullable=False),
    Column("last_tick_at", LONG_TEXT, nullable=False),
    Column("tick_seq", Integer, nullable=False, server_default="0"),
    Column("interval_s", Float, nullable=False),
    Column("next_wake_at", LONG_TEXT),
    Column("next_task_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("next_task_name", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("running_count", Integer, nullable=False, server_default="0"),
    Column("tasks_total", Integer, nullable=False, server_default="0"),
    Column("last_error", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("last_error_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    CheckConstraint("id = 1", name="ck_scheduler_heartbeat_one_row"),
)

# Columns come from the dataclasses themselves, so tables and records cannot
# drift — the records have too many fields to keep by hand.
_TASK_FIELDS = tuple(f.name for f in fields(TaskRecord))
_TASK_COLUMNS = [tasks.c[name] for name in _TASK_FIELDS]
_RUN_FIELDS = tuple(f.name for f in fields(TaskRunRecord))
_RUN_COLUMNS = [task_runs.c[name] for name in _RUN_FIELDS]
_BEAT_FIELDS = tuple(f.name for f in fields(SchedulerHeartbeat))
_BEAT_COLUMNS = [scheduler_heartbeat.c[name] for name in _BEAT_FIELDS]
# How many ids one DELETE … IN names: well inside every database's limit on
# bound parameters.
_DELETE_BATCH = 500


def _task(row: Sequence[Any]) -> TaskRecord:
    return TaskRecord(**dict(zip(_TASK_FIELDS, row, strict=True)))


def _run(row: Sequence[Any]) -> TaskRunRecord:
    return TaskRunRecord(**dict(zip(_RUN_FIELDS, row, strict=True)))


def _batches(ids: Sequence[str]) -> list[Sequence[str]]:
    return [ids[start:start + _DELETE_BATCH] for start in range(0, len(ids), _DELETE_BATCH)]


class TaskStoreMixin(SqlBase):
    """The TaskStore/SchedulerStateStore facets of the relational store."""

    # -- reads ---------------------------------------------------------------

    async def get_task(self, task_id: str) -> TaskRecord | None:
        async with self._connect() as connection:
            row = (await connection.execute(select(*_TASK_COLUMNS).where(tasks.c.id == task_id))).first()
        return _task(row) if row else None

    async def find_task(
        self, agent: str, name: str, *, conversation_id: str | None = None
    ) -> TaskRecord | None:
        query = select(*_TASK_COLUMNS).where(
            tasks.c.agent == agent, tasks.c.name == name, tasks.c.state != STATE_DONE
        )
        if conversation_id is not None:
            query = query.where(tasks.c.conversation_id == conversation_id)
        async with self._connect() as connection:
            row = (await connection.execute(query.order_by(tasks.c.created_at, tasks.c.id))).first()
        return _task(row) if row else None

    async def count_tasks(self, agent: str | None = None, *, conversation_id: str | None = None) -> int:
        query = select(func.count()).select_from(tasks).where(tasks.c.state != STATE_DONE)
        if agent:
            query = query.where(tasks.c.agent == agent)
        if conversation_id:
            query = query.where(tasks.c.conversation_id == conversation_id)
        async with self._connect() as connection:
            return int((await connection.execute(query)).scalar_one())

    async def list_tasks(
        self, agent: str | None = None, *, conversation_id: str | None = None,
        created_by: str | None = None,
    ) -> list[TaskRecord]:
        query = select(*_TASK_COLUMNS)
        if agent:
            query = query.where(tasks.c.agent == agent)
        if conversation_id:
            query = query.where(tasks.c.conversation_id == conversation_id)
        if created_by:
            query = query.where(tasks.c.created_by == created_by)
        # id breaks ties: created_at has second resolution, and two tasks made
        # in the same second would otherwise come back in whatever order the
        # sorter felt like — which a paged view turns into a row shown twice or
        # not at all.
        async with self._connect() as connection:
            rows = (await connection.execute(query.order_by(tasks.c.created_at, tasks.c.id))).all()
        return [_task(row) for row in rows]

    async def due_tasks(self, now: str, *, limit: int = 50) -> list[TaskRecord]:
        query = (
            select(*_TASK_COLUMNS)
            .where(
                tasks.c.state.in_((STATE_IDLE, STATE_RUNNING)),
                tasks.c.due_at.is_not(None),
                tasks.c.due_at <= now,
            )
            .order_by(tasks.c.due_at, tasks.c.id)
            .limit(limit)
        )
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [_task(row) for row in rows]

    async def peek_next(self) -> TaskRecord | None:
        query = (
            select(*_TASK_COLUMNS)
            .where(tasks.c.state == STATE_IDLE, tasks.c.next_run_at.is_not(None))
            .order_by(tasks.c.next_run_at, tasks.c.id)
            .limit(1)
        )
        async with self._connect() as connection:
            row = (await connection.execute(query)).first()
        return _task(row) if row else None

    async def list_runs(self, task_id: str, *, limit: int = 20) -> list[TaskRunRecord]:
        query = (
            select(*_RUN_COLUMNS)
            .where(task_runs.c.task_id == task_id)
            .order_by(task_runs.c.scheduled_at.desc(), task_runs.c.run_id.desc())
            .limit(limit)
        )
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [_run(row) for row in rows]

    async def unnotified_runs(self, *, limit: int = 20) -> list[TaskRunRecord]:
        query = (
            select(*_RUN_COLUMNS)
            .where(task_runs.c.notified == 0, task_runs.c.status != RUN_RUNNING)
            .order_by(task_runs.c.finished_at, task_runs.c.run_id)
            .limit(limit)
        )
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [_run(row) for row in rows]

    async def running_runs(self) -> list[TaskRunRecord]:
        async with self._connect() as connection:
            rows = (await connection.execute(
                select(*_RUN_COLUMNS).where(task_runs.c.status == RUN_RUNNING).order_by(task_runs.c.run_id)
            )).all()
        return [_run(row) for row in rows]

    # -- admin ---------------------------------------------------------------

    async def create_task(self, task: TaskRecord) -> None:
        values = asdict(task)
        check_no_nul(self._engine, "tasks", values)
        async with self._begin() as connection:
            await connection.execute(tasks.insert().values(**values))

    async def delete_task(self, task_id: str) -> TaskRecord | None:
        async with self._begin() as connection:
            row = (await connection.execute(select(*_TASK_COLUMNS).where(tasks.c.id == task_id))).first()
            if row is None:
                return None
            # The ledger goes with the task. Keeping it would only accumulate
            # rows nothing can reach: every reader of a run looks the task up
            # first, so an orphaned history is invisible as well as unbounded.
            await self._delete_tasks(connection, [task_id])
        return _task(row)

    async def set_paused(
        self, task_id: str, paused: bool, *, now: str,
        next_run_at: str | None = None, due_at: str | None = None,
    ) -> bool:
        state = STATE_PAUSED if paused else STATE_IDLE
        async with self._begin() as connection:
            result = await connection.execute(
                update(tasks)
                .where(tasks.c.id == task_id, tasks.c.state != STATE_RUNNING)
                .values(state=state, next_run_at=next_run_at, due_at=due_at, updated_at=now)
            )
        return result.rowcount == 1

    async def request_run_now(self, task_id: str, *, now: str) -> bool:
        async with self._begin() as connection:
            result = await connection.execute(
                update(tasks)
                .where(tasks.c.id == task_id, tasks.c.state == STATE_IDLE)
                .values(next_run_at=now, due_at=now, updated_at=now)
            )
        return result.rowcount == 1

    async def reschedule(
        self, task_id: str, *, next_run_at: str | None, due_at: str | None, now: str
    ) -> None:
        async with self._begin() as connection:
            await connection.execute(
                update(tasks)
                .where(tasks.c.id == task_id)
                .values(next_run_at=next_run_at, due_at=due_at, updated_at=now)
            )

    async def delete_tasks(self, agent: str, *, conversation_id: str) -> int:
        async with self._begin() as connection:
            ids = list((await connection.execute(
                select(tasks.c.id).where(tasks.c.agent == agent, tasks.c.conversation_id == conversation_id)
            )).scalars())
            await self._delete_tasks(connection, ids)
        return len(ids)

    async def prune_tasks(self, *, done_before: str) -> int:
        async with self._begin() as connection:
            ids = list((await connection.execute(
                select(tasks.c.id).where(tasks.c.state == STATE_DONE, tasks.c.updated_at < done_before)
            )).scalars())
            await self._delete_tasks(connection, ids)
        return len(ids)

    @staticmethod
    async def _delete_tasks(connection: AsyncConnection, ids: Sequence[str]) -> None:
        for batch in _batches(ids):
            await connection.execute(delete(task_runs).where(task_runs.c.task_id.in_(batch)))
            await connection.execute(delete(tasks).where(tasks.c.id.in_(batch)))

    async def prune_runs(self, *, keep_per_task: int, before: str) -> int:
        # Each run's place among its task's, newest first. The ids are read
        # before they are deleted: MySQL refuses a DELETE whose subquery reads
        # the table it deletes from.
        recency = func.row_number().over(
            partition_by=task_runs.c.task_id,
            order_by=(task_runs.c.scheduled_at.desc(), task_runs.c.run_id.desc()),
        ).label("recency")
        ranked = select(task_runs.c.run_id, task_runs.c.finished_at, recency).subquery("ranked")
        prunable = select(ranked.c.run_id).where(
            ranked.c.recency > keep_per_task,
            ranked.c.finished_at != "",
            ranked.c.finished_at < before,
        )
        async with self._begin() as connection:
            ids = list((await connection.execute(prunable)).scalars())
            for batch in _batches(ids):
                await connection.execute(delete(task_runs).where(task_runs.c.run_id.in_(batch)))
        return len(ids)

    # -- the atomic state machines -------------------------------------------

    async def claim_due(
        self, *, task_id: str, seen_due_at: str, next_run_at: str | None,
        due_at: str | None, run: TaskRunRecord, owner: str, lease_until: str, now: str,
    ) -> TaskRunRecord | None:
        values = asdict(run)
        check_no_nul(self._engine, "task_runs", values)
        try:
            async with self._begin() as connection:
                # `due_at = seen_due_at` is the optimistic-concurrency token:
                # nobody can have advanced this schedule between our read and
                # this write without changing it.
                claimed = await connection.execute(
                    update(tasks)
                    .where(
                        tasks.c.id == task_id,
                        tasks.c.state == STATE_IDLE,
                        tasks.c.due_at.is_not(None),
                        tasks.c.due_at == seen_due_at,
                    )
                    .values(
                        state=STATE_RUNNING, claim_owner=owner, claim_at=now, lease_until=lease_until,
                        next_run_at=next_run_at, due_at=due_at, last_run_at=now,
                        run_count=tasks.c.run_count + 1, updated_at=now,
                    )
                )
                if claimed.rowcount != 1:
                    return None
                await connection.execute(task_runs.insert().values(**values))
        except Exception as exc:
            if lost_race(exc):  # UNIQUE (task_id, scheduled_at): the claim rolled back with it
                return None
            raise
        return run

    async def record_skip(
        self, *, task_id: str, seen_due_at: str, run: TaskRunRecord,
        next_run_at: str | None, due_at: str | None, now: str, done: bool = False,
    ) -> bool:
        values = asdict(run)
        check_no_nul(self._engine, "task_runs", values)
        # No lease: nothing is going to run. The task's own state is left
        # alone, so an overlap skip cannot un-claim the run in flight — unless
        # this was its last occurrence (``done``) and nothing runs.
        advance = update(tasks).where(
            tasks.c.id == task_id, tasks.c.due_at.is_not(None), tasks.c.due_at == seen_due_at
        ).values(
            next_run_at=next_run_at, due_at=due_at, miss_count=tasks.c.miss_count + 1,
            last_status=run.status, updated_at=now,
        )
        if done:
            advance = advance.where(tasks.c.state != STATE_RUNNING).values(state=STATE_DONE)
        try:
            async with self._begin() as connection:
                if (await connection.execute(advance)).rowcount != 1:
                    return False
                await connection.execute(task_runs.insert().values(**values))
        except Exception as exc:
            if lost_race(exc):
                return False
            raise
        return True

    async def complete_run(
        self, *, run_id: str, task_id: str, status: str, finished_at: str,
        duration_ms: int, detail: str = "", reply_chars: int = 0,
        tool_calls: int = 0, failed: bool = False, release_state: str = STATE_IDLE,
        busy_since: str = "",
    ) -> None:
        check_no_nul(self._engine, "task_runs", {"detail": detail, "status": status})
        async with self._begin() as connection:
            # `status = running` guards against overwriting a verdict already
            # written by a reclaim: a run that came back after being declared
            # interrupted must not un-declare itself.
            closed = await connection.execute(
                update(task_runs)
                .where(task_runs.c.run_id == run_id, task_runs.c.status == RUN_RUNNING)
                .values(
                    status=status, finished_at=finished_at, duration_ms=duration_ms,
                    detail=detail, reply_chars=reply_chars, tool_calls=tool_calls,
                )
            )
            if closed.rowcount != 1:
                return
            await connection.execute(
                update(tasks)
                .where(tasks.c.id == task_id)
                .values(
                    state=release_state, claim_owner="", lease_until="", last_status=status,
                    consecutive_failures=tasks.c.consecutive_failures + 1 if failed else 0,
                    busy_since=busy_since, updated_at=finished_at,
                )
            )

    async def interrupt_run(self, run_id: str, *, now: str, detail: str) -> bool:
        check_no_nul(self._engine, "task_runs", {"detail": detail})
        async with self._begin() as connection:
            closed = await connection.execute(
                update(task_runs)
                .where(task_runs.c.run_id == run_id, task_runs.c.status == RUN_RUNNING)
                .values(status=RUN_INTERRUPTED, finished_at=now, detail=detail)
            )
            if closed.rowcount != 1:
                return False
            task_id = (await connection.execute(
                select(task_runs.c.task_id).where(task_runs.c.run_id == run_id)
            )).scalar_one()
            # A one-off whose only occurrence was taken has nothing further to
            # run: finished, as it would be had the run ended.
            await connection.execute(
                update(tasks)
                .where(tasks.c.id == task_id, tasks.c.state == STATE_RUNNING)
                .values(
                    state=case((tasks.c.next_run_at.is_(None), STATE_DONE), else_=STATE_IDLE),
                    claim_owner="", lease_until="", last_status=RUN_INTERRUPTED,
                    consecutive_failures=tasks.c.consecutive_failures + 1, updated_at=now,
                )
            )
        return True

    async def claim_notice(self, run_id: str) -> bool:
        async with self._begin() as connection:
            result = await connection.execute(
                update(task_runs)
                .where(task_runs.c.run_id == run_id, task_runs.c.notified == 0)
                .values(notified=1)
            )
        return result.rowcount == 1

    async def unclaim_notice(self, run_id: str) -> None:
        async with self._begin() as connection:
            await connection.execute(update(task_runs).where(task_runs.c.run_id == run_id).values(notified=0))

    # -- the scheduler's own state -------------------------------------------

    async def write_heartbeat(self, beat: SchedulerHeartbeat) -> None:
        values = {"id": 1, **asdict(beat)}
        check_no_nul(self._engine, "scheduler_heartbeat", values)
        async with self._begin() as connection:
            await connection.execute(upsert(self._engine, scheduler_heartbeat, values, ["id"]))

    async def read_heartbeat(self) -> SchedulerHeartbeat | None:
        async with self._connect() as connection:
            row = (await connection.execute(
                select(*_BEAT_COLUMNS).where(scheduler_heartbeat.c.id == 1)
            )).first()
        return SchedulerHeartbeat(**dict(zip(_BEAT_FIELDS, row, strict=True))) if row else None
