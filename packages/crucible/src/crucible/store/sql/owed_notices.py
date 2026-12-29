# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The OwedNoticeStore facet of the relational store: one row per notice a
conversation is owed, said while no turn of it ran.

Notices of one moment are read back in the order they were owed: an
autoincrement ``id`` breaks the tie, where a database's own row order is no
promise.
"""

from dataclasses import asdict

from sqlalchemy import (
    Column,
    ColumnElement,
    Index,
    Integer,
    Table,
    and_,
    delete,
    select,
)

from crucible.ports.owed_notices import OwedNotice
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, metadata

owed_notices = Table(
    "owed_notices", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("conversation", KEY, nullable=False),  # the gateway's own key for the conversation
    Column("owner", LONG_TEXT, nullable=False),  # whom it is shown to; '' = whoever comes back
    Column("code", LONG_TEXT, nullable=False),
    Column("text", LONG_TEXT, nullable=False),
    Column("owed_at", ISO, nullable=False),
    Index("owed_notices_conversation", "conversation", "owed_at"),
    Index("owed_notices_owed_at", "owed_at"),
)
_COLUMNS = tuple(owed_notices.c[name] for name in ("conversation", "owner", "code", "text", "owed_at"))


def _theirs_and_nobodys(conversation: str, owner: str) -> ColumnElement[bool]:
    return and_(owed_notices.c.conversation == conversation, owed_notices.c.owner.in_((owner, "")))


class OwedNoticeStoreMixin(SqlBase):
    async def owe_notice(self, record: OwedNotice) -> None:
        values = asdict(record)
        check_no_nul(self._engine, "owed_notices", values)
        async with self._begin() as connection:
            await connection.execute(owed_notices.insert().values(**values))

    async def owed_notices(self, conversation: str, owner: str) -> list[OwedNotice]:
        async with self._connect() as connection:
            rows = await connection.execute(
                select(*_COLUMNS)
                .where(_theirs_and_nobodys(conversation, owner))
                .order_by(owed_notices.c.owed_at, owed_notices.c.id)
            )
            return [OwedNotice(*row) for row in rows]

    async def settle_notices(self, conversation: str, owner: str) -> None:
        async with self._begin() as connection:
            await connection.execute(delete(owed_notices).where(_theirs_and_nobodys(conversation, owner)))

    async def drop_notices_before(self, owed_at: str) -> int:
        async with self._begin() as connection:
            dropped = await connection.execute(delete(owed_notices).where(owed_notices.c.owed_at < owed_at))
        return dropped.rowcount
