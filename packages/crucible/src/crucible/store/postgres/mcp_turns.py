"""The turns MCP clients' calls opened — the McpTurnStore facet of the
PostgreSQL store: one row per turn, read by its id (a task's) or as its
conversation's newest."""

from __future__ import annotations

from crucible.ports.mcp_turns import TURN_ENDED, TURN_FAILED, McpTurnRecord
from crucible.store.postgres.base import PostgresBase, RecordTable, affected_rows


class PostgresMcpTurnMixin(PostgresBase):
    MCP_TURN_TABLE = RecordTable.of(
        McpTurnRecord, "mcp_turns",
        columns=(
            "turn_id", "conversation", "subject", "client", "replica", "state", "started_at", "expires_at",
            "request_digest", "cancel_requested",
        ),
        body="body",
    )
    MCP_TURN_ENDED_STATES = sorted(TURN_ENDED)

    async def save_mcp_turn(self, record: McpTurnRecord) -> None:
        pool = await self._ready()
        table = self.MCP_TURN_TABLE
        # A save rewrites everything but the cancel mark, which another replica
        # may have set meanwhile.
        await pool.execute(
            f"{table.insert()} ON CONFLICT (turn_id) DO UPDATE SET "
            f"{table.set_from_excluded(keep=('turn_id', 'cancel_requested'))}",
            *table.values(record),
        )

    async def get_mcp_turn(self, turn_id: str) -> McpTurnRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.MCP_TURN_TABLE.column_list()} FROM mcp_turns WHERE turn_id = $1", turn_id)
        return self.MCP_TURN_TABLE.from_row(row) if row else None

    async def latest_mcp_turn(self, conversation: str) -> McpTurnRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.MCP_TURN_TABLE.column_list()} FROM mcp_turns WHERE conversation = $1 ORDER BY started_at DESC LIMIT 1",
            conversation,
        )
        return self.MCP_TURN_TABLE.from_row(row) if row else None

    async def find_mcp_turn(self, subject: str, client: str, request_digest: str) -> McpTurnRecord | None:
        if not request_digest:
            return None
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.MCP_TURN_TABLE.column_list()} FROM mcp_turns WHERE subject = $1 AND client = $2 AND request_digest = $3 "
            "AND state <> ALL($4::text[]) ORDER BY started_at DESC LIMIT 1",
            subject, client, request_digest, self.MCP_TURN_ENDED_STATES,
        )
        return self.MCP_TURN_TABLE.from_row(row) if row else None

    async def request_mcp_cancel(self, turn_id: str) -> bool:
        pool = await self._ready()
        status = await pool.execute("UPDATE mcp_turns SET cancel_requested = TRUE WHERE turn_id = $1", turn_id)
        return affected_rows(status) == 1

    async def fail_mcp_turns(self, replica: str, reason: str, now: str, expires_at: str) -> int:
        pool = await self._ready()
        merged = self.MCP_TURN_TABLE.merge(3, "step", "answer", "is_error", "updated_at")
        status = await pool.execute(
            f"UPDATE mcp_turns SET state = $1, expires_at = $2, {merged} "
            "WHERE replica = $7 AND state <> ALL($8::text[])",
            TURN_FAILED, expires_at, "", reason, True, now, replica, self.MCP_TURN_ENDED_STATES,
        )
        return affected_rows(status)

    async def purge_mcp_turns(self, now: str) -> int:
        pool = await self._ready()
        return affected_rows(await pool.execute("DELETE FROM mcp_turns WHERE expires_at <= $1", now))
