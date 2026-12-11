"""What one turn's tool calls were, kept for the widget that shows them — the
TraceStore facet of the PostgreSQL store.

One row per turn that called a tool, written once when the turn ends; the
widget's clicks only ever read it. Rows carry no results — see
``TraceRecord`` — so nothing here is a place a granted value could land.

The columns are what a trace is found by: its token, what it belongs to (the
conversation, and the message its widget is drawn in) and when it ended, for
pruning. The rest is the body. ``calls`` stays a string inside it: the
record owns that shape and the store does not look into it.
"""

from __future__ import annotations

from crucible.ports.traces import TraceRecord
from crucible.store.postgres.base import PostgresBase, RecordTable, affected_rows


class PostgresTraceMixin(PostgresBase):
    TRACE_TABLE = RecordTable.of(
        TraceRecord, "tool_traces", columns=("token", "conversation_id", "post_id", "finished_at"), body="body"
    )

    async def create_trace(self, record: TraceRecord) -> None:
        pool = await self._ready()
        await pool.execute(self.TRACE_TABLE.insert(), *self.TRACE_TABLE.values(record))

    async def get_trace(self, token: str) -> TraceRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.TRACE_TABLE.column_list()} FROM tool_traces WHERE token = $1", token)
        return self.TRACE_TABLE.from_row(row) if row else None

    async def prune_traces(self, *, before: str) -> int:
        pool = await self._ready()
        return affected_rows(await pool.execute("DELETE FROM tool_traces WHERE finished_at < $1", before))
