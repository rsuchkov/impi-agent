# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What one turn's tool calls were, kept for the widget that shows them — the
TraceStore facet of the relational store.

One row per turn that called a tool, written once when the turn ends; the
widget's clicks only ever read it. Rows carry no results — see
``TraceRecord`` — so nothing here is a place a granted value could land.
"""

from dataclasses import asdict, fields

from sqlalchemy import Column, Index, Table, delete, select, text

from crucible.ports.traces import TraceRecord
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, metadata

tool_traces = Table(
    "tool_traces", metadata,
    Column("token", KEY, primary_key=True),
    Column("agent", LONG_TEXT, nullable=False),
    Column("channel_id", LONG_TEXT, nullable=False),
    Column("conversation_id", LONG_TEXT, nullable=False),
    Column("kind", LONG_TEXT, nullable=False),
    Column("created_at", LONG_TEXT, nullable=False),
    Column("finished_at", ISO, nullable=False),
    Column("calls", LONG_TEXT, nullable=False),
    Column("post_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("owner", LONG_TEXT, nullable=False, server_default=text("('')")),
    # Pruning is by age; nothing else ever scans the table.
    Index("idx_traces_finished", "finished_at"),
)

# Column order comes from the dataclass, so the table and records cannot drift.
_FIELDS = tuple(f.name for f in fields(TraceRecord))
_COLUMNS = tuple(tool_traces.c[name] for name in _FIELDS)


class TraceStoreMixin(SqlBase):
    """The TraceStore facet of the relational store."""

    async def create_trace(self, record: TraceRecord) -> None:
        values = asdict(record)
        check_no_nul(self._engine, "tool_traces", values)
        async with self._begin() as connection:
            await connection.execute(tool_traces.insert().values(**values))

    async def get_trace(self, token: str) -> TraceRecord | None:
        async with self._connect() as connection:
            row = (await connection.execute(select(*_COLUMNS).where(tool_traces.c.token == token))).first()
        return TraceRecord(**dict(zip(_FIELDS, row, strict=True))) if row else None

    async def prune_traces(self, *, before: str) -> int:
        async with self._begin() as connection:
            pruned = await connection.execute(delete(tool_traces).where(tool_traces.c.finished_at < before))
        return pruned.rowcount
