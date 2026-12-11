"""What turns cost at the model — the UsageStore facet of the PostgreSQL store.

One row per turn that reported a cost; read summed by agent, and by person,
since a moment — what a budget is checked against before a turn.
"""

from __future__ import annotations

from crucible.store.base import UsageRecord, UsageSum
from crucible.store.postgres.base import PostgresBase, RecordTable, affected_rows


class PostgresUsageMixin(PostgresBase):
    # What is summed is a column; the token kinds summed into ``total`` are the body.
    USAGE_TABLE = RecordTable.of(UsageRecord, "usage", columns=("agent", "user_id", "at", "total", "cost_usd"), body="body")

    async def add_usage(self, record: UsageRecord) -> None:
        pool = await self._ready()
        await pool.execute(self.USAGE_TABLE.insert(), *self.USAGE_TABLE.values(record))

    async def usage_since(self, agent: str, since: str, *, user_id: str | None = None) -> UsageSum:
        pool = await self._ready()
        row = await pool.fetchrow(
            "SELECT COALESCE(SUM(total), 0) AS total, COALESCE(SUM(cost_usd), 0) AS cost_usd FROM usage "
            "WHERE agent = $1 AND at >= $2 AND ($3::text IS NULL OR user_id = $3)",
            agent, since, user_id,
        )
        assert row is not None  # an aggregate always answers
        return UsageSum(total=int(row["total"]), cost_usd=float(row["cost_usd"]))

    async def prune_usage(self, *, before: str) -> int:
        pool = await self._ready()
        return affected_rows(await pool.execute("DELETE FROM usage WHERE at < $1", before))
