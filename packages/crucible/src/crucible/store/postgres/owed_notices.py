"""The OwedNoticeStore facet of the PostgreSQL store: one row per notice a
conversation is owed, said while no turn of it ran."""

from __future__ import annotations

from crucible.ports.owed_notices import OwedNotice
from crucible.store.postgres.base import PostgresBase, RecordTable, affected_rows


class PostgresOwedNoticeMixin(PostgresBase):
    # The row's id is the store's — the order notices owed in one moment were
    # owed in — not the record's.
    OWED_NOTICE_TABLE = RecordTable.of(
        OwedNotice, "owed_notices", columns=("conversation", "owner", "owed_at"), body="body"
    )

    async def owe_notice(self, record: OwedNotice) -> None:
        pool = await self._ready()
        await pool.execute(self.OWED_NOTICE_TABLE.insert(), *self.OWED_NOTICE_TABLE.values(record))

    async def owed_notices(self, conversation: str, owner: str) -> list[OwedNotice]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.OWED_NOTICE_TABLE.column_list()} FROM owed_notices WHERE conversation = $1 AND owner IN ($2, '') "
            "ORDER BY owed_at, id",
            conversation, owner,
        )
        return [self.OWED_NOTICE_TABLE.from_row(row) for row in rows]

    async def settle_notices(self, conversation: str, owner: str) -> None:
        pool = await self._ready()
        await pool.execute(
            "DELETE FROM owed_notices WHERE conversation = $1 AND owner IN ($2, '')", conversation, owner
        )

    async def drop_notices_before(self, owed_at: str) -> int:
        pool = await self._ready()
        return affected_rows(await pool.execute("DELETE FROM owed_notices WHERE owed_at < $1", owed_at))
