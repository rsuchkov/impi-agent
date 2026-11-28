"""The OwedNoticeStore facet of the SQLite store: one row per notice a
conversation is owed, said while no turn of it ran."""

import asyncio

from crucible.ports.owed_notices import OwedNotice
from crucible.store.sqlite.base import SqliteBase

_SCHEMA = """
CREATE TABLE IF NOT EXISTS owed_notices (
  conversation TEXT NOT NULL,   -- the gateway's own key for the conversation
  owner        TEXT NOT NULL,   -- whom it is shown to; '' = whoever comes back
  code         TEXT NOT NULL,
  text         TEXT NOT NULL,
  owed_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS owed_notices_conversation ON owed_notices (conversation, owed_at);
CREATE INDEX IF NOT EXISTS owed_notices_owed_at ON owed_notices (owed_at);
"""
_COLUMNS = "conversation, owner, code, text, owed_at"


class OwedNoticeStoreMixin(SqliteBase):
    def _create_owed_notice_table(self) -> None:
        self._conn.executescript(_SCHEMA)

    def owe_notice_sync(self, r: OwedNotice) -> None:
        with self._lock:
            self._conn.execute(
                f"INSERT INTO owed_notices ({_COLUMNS}) VALUES (?, ?, ?, ?, ?)",
                (r.conversation, r.owner, r.code, r.text, r.owed_at),
            )
            self._conn.commit()

    def owed_notices_sync(self, conversation: str, owner: str) -> list[OwedNotice]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_COLUMNS} FROM owed_notices WHERE conversation = ? AND owner IN (?, '') "
                "ORDER BY owed_at, rowid",
                (conversation, owner),
            ).fetchall()
        return [OwedNotice(*row) for row in rows]

    def settle_notices_sync(self, conversation: str, owner: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM owed_notices WHERE conversation = ? AND owner IN (?, '')", (conversation, owner),
            )
            self._conn.commit()

    def drop_notices_before_sync(self, owed_at: str) -> int:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM owed_notices WHERE owed_at < ?", (owed_at,))
            self._conn.commit()
        return cursor.rowcount

    async def owe_notice(self, record: OwedNotice) -> None:
        await asyncio.to_thread(self.owe_notice_sync, record)

    async def owed_notices(self, conversation: str, owner: str) -> list[OwedNotice]:
        return await asyncio.to_thread(self.owed_notices_sync, conversation, owner)

    async def settle_notices(self, conversation: str, owner: str) -> None:
        await asyncio.to_thread(self.settle_notices_sync, conversation, owner)

    async def drop_notices_before(self, owed_at: str) -> int:
        return await asyncio.to_thread(self.drop_notices_before_sync, owed_at)
