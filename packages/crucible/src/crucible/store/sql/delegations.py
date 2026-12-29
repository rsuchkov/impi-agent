# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The tasks agents handed one another — the DelegationStore facet of the
relational store.

One row per task, written when it starts and replaced as it ends; the asker
reads it by id. The answer is bounded by the service before it gets here.
Ending is a compare-and-swap: the row is replaced only while it still says
running, so of two ends racing one wins.
"""

from dataclasses import asdict, fields
from typing import Any

from sqlalchemy import Column, Index, Integer, Row, Table, select, text, update

from crucible.ports.delegation import DELEGATION_RUNNING
from crucible.store.base import DelegationRecord
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul, upsert
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, WORD, metadata

delegations = Table(
    "delegations", metadata,
    Column("id", KEY, primary_key=True),
    Column("agent", KEY, nullable=False),
    Column("to", LONG_TEXT, nullable=False),
    Column("channel_id", LONG_TEXT, nullable=False),
    Column("conversation_id", KEY, nullable=False),
    Column("kind", LONG_TEXT, nullable=False),
    Column("gateway", LONG_TEXT, nullable=False),
    Column("task", LONG_TEXT, nullable=False),
    Column("user_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("status", WORD, nullable=False),
    Column("started_at", ISO, nullable=False),
    Column("files", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("attributes", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("finished_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("answer", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("notice", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("delivered_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("to_conversation_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("trusted", Integer, nullable=False, server_default="0"),
    Column("replica", LONG_TEXT, nullable=False, server_default=text("('')")),
    # A restart asks for every task still running; a conversation asks for its own.
    Index("idx_delegations_status", "status"),
    Index("idx_delegations_from", "agent", "conversation_id", "started_at"),
)

# Column order comes from the dataclass, so the table and records cannot drift.
_FIELDS = tuple(f.name for f in fields(DelegationRecord))
_COLUMNS = tuple(delegations.c[name] for name in _FIELDS)


def _values(record: DelegationRecord) -> dict[str, Any]:
    values = asdict(record)
    values["trusted"] = int(record.trusted)
    return values


def _record(row: Row) -> DelegationRecord:
    values = dict(zip(_FIELDS, row, strict=True))
    values["trusted"] = bool(values["trusted"])
    return DelegationRecord(**values)


class DelegationStoreMixin(SqlBase):
    """The DelegationStore facet of the relational store."""

    async def save_delegation(self, record: DelegationRecord) -> None:
        values = _values(record)
        check_no_nul(self._engine, "delegations", values)
        async with self._begin() as connection:
            await connection.execute(upsert(self._engine, delegations, values, ["id"]))

    async def end_delegation(self, record: DelegationRecord) -> bool:
        values = _values(record)
        check_no_nul(self._engine, "delegations", values)
        del values["id"]
        async with self._begin() as connection:
            ended = await connection.execute(
                update(delegations)
                .where(delegations.c.id == record.id, delegations.c.status == DELEGATION_RUNNING)
                .values(**values)
            )
        return ended.rowcount == 1

    async def get_delegation(self, task_id: str) -> DelegationRecord | None:
        async with self._connect() as connection:
            row = (await connection.execute(select(*_COLUMNS).where(delegations.c.id == task_id))).first()
        return _record(row) if row else None

    async def running_delegations(self) -> list[DelegationRecord]:
        async with self._connect() as connection:
            rows = await connection.execute(
                select(*_COLUMNS)
                .where(delegations.c.status == DELEGATION_RUNNING)
                .order_by(delegations.c.started_at, delegations.c.id)
            )
            return [_record(row) for row in rows]

    async def list_delegations(
        self, agent: str, *, conversation_id: str, running_only: bool = False
    ) -> list[DelegationRecord]:
        query = select(*_COLUMNS).where(
            delegations.c.agent == agent, delegations.c.conversation_id == conversation_id
        )
        if running_only:
            query = query.where(delegations.c.status == DELEGATION_RUNNING)
        async with self._connect() as connection:
            rows = await connection.execute(query.order_by(delegations.c.started_at, delegations.c.id))
            return [_record(row) for row in rows]
