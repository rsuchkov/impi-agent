"""Scheduled tasks, their run history and the scheduler's proof of life — the
TaskStore / SchedulerStateStore facets of the PostgreSQL store.

Two methods are state machines rather than plain writes — the claim and the
skip — and both are one transaction: the compare-and-swap on the task, with
``due_at = seen_due_at`` as the token, and the run row, whose
``UNIQUE (task_id, scheduled_at)`` refuses a second firing of one occurrence.
A lost swap writes nothing; a refused run row raises out of the transaction
and takes the swap back with it.
"""

from __future__ import annotations

import asyncpg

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
from crucible.store.postgres.base import PostgresBase, RecordTable, affected_rows


class PostgresTaskMixin(PostgresBase):
    """Scheduled work and its run history, on Postgres."""

    # The counters are columns: they are counted on in place.
    TASK_TABLE = RecordTable.of(
        TaskRecord, "tasks",
        columns=(
            "id", "agent", "name", "conversation_id", "state", "next_run_at", "due_at", "created_by",
            "created_at", "updated_at", "run_count", "miss_count", "consecutive_failures",
        ),
        body="body",
    )
    TASK_RUN_TABLE = RecordTable.of(
        TaskRunRecord, "task_runs",
        columns=("run_id", "task_id", "scheduled_at", "finished_at", "status", "notified"), body="body",
    )
    # One row, id 1, which is the table's and not the record's: all of the record is the body.
    HEARTBEAT_TABLE = RecordTable.of(SchedulerHeartbeat, "scheduler_heartbeat", body="body")

    # -- reads ----------------------------------------------------------------

    async def get_task(self, task_id: str) -> TaskRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.TASK_TABLE.column_list()} FROM tasks WHERE id = $1", task_id)
        return self.TASK_TABLE.from_row(row) if row else None

    async def find_task(
        self, agent: str, name: str, *, conversation_id: str | None = None
    ) -> TaskRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.TASK_TABLE.column_list()} FROM tasks WHERE agent = $1 AND name = $2 AND state <> $3 "
            "AND ($4::text IS NULL OR conversation_id = $4) ORDER BY created_at, id LIMIT 1",
            agent, name, STATE_DONE, conversation_id,
        )
        return self.TASK_TABLE.from_row(row) if row else None

    async def list_tasks(
        self, agent: str | None = None, *, conversation_id: str | None = None,
        created_by: str | None = None,
    ) -> list[TaskRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.TASK_TABLE.column_list()} FROM tasks "
            "WHERE (COALESCE($1, '') = '' OR agent = $1) AND (COALESCE($2, '') = '' OR conversation_id = $2) "
            "AND (COALESCE($3, '') = '' OR created_by = $3) "
            # id breaks ties: created_at has second resolution, and two tasks
            # made in the same second would otherwise come back in whatever
            # order the sorter felt like — which a paged view turns into a row
            # shown twice or not at all.
            "ORDER BY created_at, id",
            agent, conversation_id, created_by,
        )
        return [self.TASK_TABLE.from_row(row) for row in rows]

    async def count_tasks(self, agent: str | None = None, *, conversation_id: str | None = None) -> int:
        pool = await self._ready()
        return await pool.fetchval(
            "SELECT COUNT(*) FROM tasks WHERE state <> $1 "
            "AND (COALESCE($2, '') = '' OR agent = $2) AND (COALESCE($3, '') = '' OR conversation_id = $3)",
            STATE_DONE, agent, conversation_id,
        )

    async def due_tasks(self, now: str, *, limit: int = 50) -> list[TaskRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.TASK_TABLE.column_list()} FROM tasks "
            "WHERE state IN ($1, $2) AND due_at IS NOT NULL AND due_at <= $3 ORDER BY due_at LIMIT $4",
            STATE_IDLE, STATE_RUNNING, now, limit,
        )
        return [self.TASK_TABLE.from_row(row) for row in rows]

    async def peek_next(self) -> TaskRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.TASK_TABLE.column_list()} FROM tasks WHERE state = $1 AND next_run_at IS NOT NULL "
            "ORDER BY next_run_at LIMIT 1",
            STATE_IDLE,
        )
        return self.TASK_TABLE.from_row(row) if row else None

    async def list_runs(self, task_id: str, *, limit: int = 20) -> list[TaskRunRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.TASK_RUN_TABLE.column_list()} FROM task_runs WHERE task_id = $1 ORDER BY scheduled_at DESC LIMIT $2",
            task_id, limit,
        )
        return [self.TASK_RUN_TABLE.from_row(row) for row in rows]

    async def unnotified_runs(self, *, limit: int = 20) -> list[TaskRunRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.TASK_RUN_TABLE.column_list()} FROM task_runs WHERE notified = 0 AND status <> $1 "
            "ORDER BY finished_at LIMIT $2",
            RUN_RUNNING, limit,
        )
        return [self.TASK_RUN_TABLE.from_row(row) for row in rows]

    # -- admin ----------------------------------------------------------------

    async def create_task(self, task: TaskRecord) -> None:
        pool = await self._ready()
        await pool.execute(self.TASK_TABLE.insert(), *self.TASK_TABLE.values(task))

    async def delete_task(self, task_id: str) -> TaskRecord | None:
        pool = await self._ready()
        async with pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(f"DELETE FROM tasks WHERE id = $1 RETURNING {self.TASK_TABLE.column_list()}", task_id)
            if row is None:
                return None
            # The ledger goes with the task. Keeping it would only accumulate
            # rows nothing can reach: every reader of a run looks the task up
            # first, so an orphaned history is invisible as well as unbounded.
            await conn.execute("DELETE FROM task_runs WHERE task_id = $1", task_id)
        return self.TASK_TABLE.from_row(row)

    async def delete_tasks(self, agent: str, *, conversation_id: str) -> int:
        pool = await self._ready()
        async with pool.acquire() as conn, conn.transaction():
            ids = await conn.fetch(
                "DELETE FROM tasks WHERE agent = $1 AND conversation_id = $2 RETURNING id", agent, conversation_id
            )
            await conn.execute("DELETE FROM task_runs WHERE task_id = ANY($1::text[])", [r["id"] for r in ids])
        return len(ids)

    async def prune_tasks(self, *, done_before: str) -> int:
        pool = await self._ready()
        async with pool.acquire() as conn, conn.transaction():
            ids = await conn.fetch(
                "DELETE FROM tasks WHERE state = $1 AND updated_at < $2 RETURNING id", STATE_DONE, done_before
            )
            await conn.execute("DELETE FROM task_runs WHERE task_id = ANY($1::text[])", [r["id"] for r in ids])
        return len(ids)

    async def set_paused(
        self, task_id: str, paused: bool, *, now: str,
        next_run_at: str | None = None, due_at: str | None = None,
    ) -> bool:
        pool = await self._ready()
        status = await pool.execute(
            "UPDATE tasks SET state = $1, next_run_at = $2, due_at = $3, updated_at = $4 "
            "WHERE id = $5 AND state <> $6",
            STATE_PAUSED if paused else STATE_IDLE, next_run_at, due_at, now, task_id, STATE_RUNNING,
        )
        return affected_rows(status) == 1

    async def request_run_now(self, task_id: str, *, now: str) -> bool:
        pool = await self._ready()
        status = await pool.execute(
            "UPDATE tasks SET next_run_at = $1, due_at = $1, updated_at = $1 WHERE id = $2 AND state = $3",
            now, task_id, STATE_IDLE,
        )
        return affected_rows(status) == 1

    async def reschedule(
        self, task_id: str, *, next_run_at: str | None, due_at: str | None, now: str
    ) -> None:
        pool = await self._ready()
        await pool.execute(
            "UPDATE tasks SET next_run_at = $1, due_at = $2, updated_at = $3 WHERE id = $4",
            next_run_at, due_at, now, task_id,
        )

    # -- the atomic state machines ---------------------------------------------

    async def claim_due(
        self, *, task_id: str, seen_due_at: str, next_run_at: str | None,
        due_at: str | None, run: TaskRunRecord, owner: str, lease_until: str, now: str,
    ) -> TaskRunRecord | None:
        pool = await self._ready()
        try:
            async with pool.acquire() as conn, conn.transaction():
                # `due_at = seen_due_at` is the optimistic-concurrency token:
                # nobody can have advanced this schedule between our read and
                # this write without changing it.
                merged = self.TASK_TABLE.merge(8, "claim_owner", "claim_at", "lease_until", "last_run_at")
                claimed = await conn.fetchval(
                    "UPDATE tasks SET state = $1, next_run_at = $2, due_at = $3, run_count = run_count + 1, "
                    f"updated_at = $4, {merged} "
                    "WHERE id = $5 AND state = $6 AND due_at IS NOT NULL AND due_at = $7 RETURNING id",
                    STATE_RUNNING, next_run_at, due_at, now, task_id, STATE_IDLE, seen_due_at,
                    owner, now, lease_until, now,
                )
                if claimed is None:
                    return None
                await conn.execute(self.TASK_RUN_TABLE.insert(), *self.TASK_RUN_TABLE.values(run))
        except asyncpg.UniqueViolationError:  # UNIQUE (task_id, scheduled_at): the claim is undone
            return None
        return run

    async def record_skip(
        self, *, task_id: str, seen_due_at: str, run: TaskRunRecord,
        next_run_at: str | None, due_at: str | None, now: str, done: bool = False,
    ) -> bool:
        pool = await self._ready()
        try:
            async with pool.acquire() as conn, conn.transaction():
                # No lease: nothing is going to run. The task's own state is
                # left alone, so an overlap skip cannot un-claim the run in
                # flight — unless this was its last occurrence (``done``) and
                # nothing runs.
                advanced = await conn.fetchval(
                    "UPDATE tasks SET next_run_at = $1, due_at = $2, miss_count = miss_count + 1, "
                    f"updated_at = $3, state = CASE WHEN $4 THEN $5 ELSE state END, {self.TASK_TABLE.merge(9, 'last_status')} "
                    "WHERE id = $6 AND due_at IS NOT NULL AND due_at = $7 AND (NOT $4 OR state <> $8) "
                    "RETURNING id",
                    next_run_at, due_at, now, done, STATE_DONE, task_id, seen_due_at, STATE_RUNNING, run.status,
                )
                if advanced is None:
                    return False
                await conn.execute(self.TASK_RUN_TABLE.insert(), *self.TASK_RUN_TABLE.values(run))
        except asyncpg.UniqueViolationError:
            return False
        return True

    async def complete_run(
        self, *, run_id: str, task_id: str, status: str, finished_at: str,
        duration_ms: int, detail: str = "", reply_chars: int = 0,
        tool_calls: int = 0, failed: bool = False, release_state: str = STATE_IDLE,
        busy_since: str = "",
    ) -> None:
        pool = await self._ready()
        async with pool.acquire() as conn, conn.transaction():
            # `status = running` guards against overwriting a verdict already
            # written by a reclaim: a run that came back after being declared
            # interrupted must not un-declare itself.
            ran = self.TASK_RUN_TABLE.merge(5, "duration_ms", "detail", "reply_chars", "tool_calls")
            closed = await conn.fetchval(
                f"UPDATE task_runs SET status = $1, finished_at = $2, {ran} "
                "WHERE run_id = $3 AND status = $4 RETURNING run_id",
                status, finished_at, run_id, RUN_RUNNING, duration_ms, detail, reply_chars, tool_calls,
            )
            if closed is None:
                return
            released = self.TASK_TABLE.merge(5, "claim_owner", "lease_until", "last_status", "busy_since")
            await conn.execute(
                "UPDATE tasks SET state = $1, "
                "consecutive_failures = CASE WHEN $2 THEN consecutive_failures + 1 ELSE 0 END, "
                f"updated_at = $3, {released} WHERE id = $4",
                release_state, failed, finished_at, task_id, "", "", status, busy_since,
            )

    async def running_runs(self) -> list[TaskRunRecord]:
        pool = await self._ready()
        rows = await pool.fetch(f"SELECT {self.TASK_RUN_TABLE.column_list()} FROM task_runs WHERE status = $1", RUN_RUNNING)
        return [self.TASK_RUN_TABLE.from_row(row) for row in rows]

    async def interrupt_run(self, run_id: str, *, now: str, detail: str) -> bool:
        pool = await self._ready()
        async with pool.acquire() as conn, conn.transaction():
            task_id = await conn.fetchval(
                f"UPDATE task_runs SET status = $1, finished_at = $2, {self.TASK_RUN_TABLE.merge(5, 'detail')} "
                "WHERE run_id = $3 AND status = $4 RETURNING task_id",
                RUN_INTERRUPTED, now, run_id, RUN_RUNNING, detail,
            )
            if task_id is None:
                return False
            # A one-off whose only occurrence was taken has nothing further to
            # run: finished, as it would be had the run ended.
            released = self.TASK_TABLE.merge(6, "claim_owner", "lease_until", "last_status")
            await conn.execute(
                "UPDATE tasks SET state = CASE WHEN next_run_at IS NULL THEN $1 ELSE $2 END, "
                f"consecutive_failures = consecutive_failures + 1, updated_at = $3, {released} "
                "WHERE id = $4 AND state = $5",
                STATE_DONE, STATE_IDLE, now, task_id, STATE_RUNNING, "", "", RUN_INTERRUPTED,
            )
        return True

    async def claim_notice(self, run_id: str) -> bool:
        pool = await self._ready()
        status = await pool.execute("UPDATE task_runs SET notified = 1 WHERE run_id = $1 AND notified = 0", run_id)
        return affected_rows(status) == 1

    async def unclaim_notice(self, run_id: str) -> None:
        pool = await self._ready()
        await pool.execute("UPDATE task_runs SET notified = 0 WHERE run_id = $1", run_id)

    async def prune_runs(self, *, keep_per_task: int, before: str) -> int:
        pool = await self._ready()
        status = await pool.execute(
            "DELETE FROM task_runs WHERE finished_at <> '' AND finished_at < $1 AND run_id NOT IN ("
            "  SELECT run_id FROM ("
            "    SELECT run_id, ROW_NUMBER() OVER (PARTITION BY task_id ORDER BY scheduled_at DESC) AS rank"
            "    FROM task_runs"
            "  ) AS ranked WHERE rank <= $2)",
            before, keep_per_task,
        )
        return affected_rows(status)

    # -- the scheduler's own state ---------------------------------------------

    async def write_heartbeat(self, beat: SchedulerHeartbeat) -> None:
        pool = await self._ready()
        await pool.execute(
            "INSERT INTO scheduler_heartbeat (id, body) VALUES (1, $1::jsonb) "
            "ON CONFLICT (id) DO UPDATE SET body = excluded.body",
            *self.HEARTBEAT_TABLE.values(beat),
        )

    async def read_heartbeat(self) -> SchedulerHeartbeat | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.HEARTBEAT_TABLE.column_list()} FROM scheduler_heartbeat WHERE id = 1")
        return self.HEARTBEAT_TABLE.from_row(row) if row else None
