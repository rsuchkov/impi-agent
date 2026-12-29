# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What turns cost at the model — the UsageStore facet of the relational store.

One row per turn that reported a cost; read summed by agent, and by person,
since a moment — what a budget is checked against before a turn.

Tokens are whole numbers and dollars a double on every database: MySQL's
plain FLOAT is single precision, and a sum of those drifts from what was
spent. MySQL and PostgreSQL hand a sum of integers back as a decimal or a
bigint, so the totals are made ``int`` and ``float`` on the way out.
"""

from dataclasses import asdict

from sqlalchemy import Column, Double, Index, Integer, Table, delete, func, select, text

from crucible.store.base import UsageRecord, UsageSum
from crucible.store.sql.base import SqlBase
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, metadata

usage = Table(
    "usage", metadata,
    Column("agent", KEY, nullable=False),
    Column("user_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("at", ISO, nullable=False),
    Column("input", Integer, nullable=False, server_default="0"),
    Column("output", Integer, nullable=False, server_default="0"),
    Column("cache_read", Integer, nullable=False, server_default="0"),
    Column("cache_write", Integer, nullable=False, server_default="0"),
    Column("total", Integer, nullable=False, server_default="0"),
    Column("cost_usd", Double, nullable=False, server_default="0"),
    # Summed by agent since a moment, and pruned by age.
    Index("idx_usage_agent_at", "agent", "at"),
)


class UsageStoreMixin(SqlBase):
    """The UsageStore facet of the relational store."""

    async def add_usage(self, record: UsageRecord) -> None:
        async with self._begin() as connection:
            await connection.execute(usage.insert().values(**asdict(record)))

    async def usage_since(self, agent: str, since: str, *, user_id: str | None = None) -> UsageSum:
        query = select(
            func.coalesce(func.sum(usage.c.total), 0), func.coalesce(func.sum(usage.c.cost_usd), 0)
        ).where(usage.c.agent == agent, usage.c.at >= since)
        if user_id is not None:
            query = query.where(usage.c.user_id == user_id)
        async with self._connect() as connection:
            row = (await connection.execute(query)).one()
        return UsageSum(total=int(row[0]), cost_usd=float(row[1]))

    async def prune_usage(self, *, before: str) -> int:
        async with self._begin() as connection:
            pruned = await connection.execute(delete(usage).where(usage.c.at < before))
        return pruned.rowcount
