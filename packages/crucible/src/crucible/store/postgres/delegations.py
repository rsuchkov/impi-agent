"""The tasks agents handed one another — the DelegationStore facet of the
PostgreSQL store.

One row per task, written when it starts and replaced as it ends; the asker
reads it by id. The answer is bounded by the service before it gets here.
"""

from __future__ import annotations

from crucible.ports.delegation import DELEGATION_RUNNING
from crucible.store.base import DelegationRecord
from crucible.store.postgres.base import PostgresBase, RecordTable


class PostgresDelegationMixin(PostgresBase):
    DELEGATION_TABLE = RecordTable.of(
        DelegationRecord, "delegations", columns=("id", "agent", "conversation_id", "status", "started_at"), body="body"
    )

    async def save_delegation(self, record: DelegationRecord) -> None:
        pool = await self._ready()
        table = self.DELEGATION_TABLE
        await pool.execute(
            f"{table.insert()} ON CONFLICT (id) DO UPDATE SET {table.set_from_excluded(keep=('id',))}",
            *table.values(record),
        )

    async def end_delegation(self, record: DelegationRecord) -> bool:
        pool = await self._ready()
        # Only a running task ends, and only once: the WHERE is the whole claim.
        table = self.DELEGATION_TABLE
        values = table.values(record)
        ended = await pool.fetchval(
            f"UPDATE delegations SET {table.set_from_params()} "
            f"WHERE id = ${len(values) + 1} AND status = ${len(values) + 2} RETURNING id",
            *values, record.id, DELEGATION_RUNNING,
        )
        return ended is not None

    async def get_delegation(self, task_id: str) -> DelegationRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.DELEGATION_TABLE.column_list()} FROM delegations WHERE id = $1", task_id)
        return self.DELEGATION_TABLE.from_row(row) if row else None

    async def running_delegations(self) -> list[DelegationRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.DELEGATION_TABLE.column_list()} FROM delegations WHERE status = $1 ORDER BY started_at, id", DELEGATION_RUNNING
        )
        return [self.DELEGATION_TABLE.from_row(row) for row in rows]

    async def list_delegations(
        self, agent: str, *, conversation_id: str, running_only: bool = False
    ) -> list[DelegationRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.DELEGATION_TABLE.column_list()} FROM delegations WHERE agent = $1 AND conversation_id = $2 "
            "AND (NOT $3 OR status = $4) ORDER BY started_at, id",
            agent, conversation_id, running_only, DELEGATION_RUNNING,
        )
        return [self.DELEGATION_TABLE.from_row(row) for row in rows]
