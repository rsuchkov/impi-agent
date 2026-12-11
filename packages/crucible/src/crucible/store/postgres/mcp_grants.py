"""What the MCP gateway's authorization server issues — the McpGrantStore
facet of the PostgreSQL store: authorizations in progress and the grants they
came to, keyed by digests of the tokens, never the tokens."""

from __future__ import annotations

from crucible.ports.mcp_grants import McpAuthRequest, McpGrant
from crucible.store.postgres.base import PostgresBase, RecordTable, affected_rows


class PostgresMcpGrantMixin(PostgresBase):
    MCP_REQUEST_TABLE = RecordTable.of(
        McpAuthRequest, "mcp_auth_requests", columns=("id", "code_hash", "expires_at"), body="body"
    )
    MCP_GRANT_TABLE = RecordTable.of(
        McpGrant, "mcp_grants",
        columns=(
            "id", "subject", "signed_in_at", "expires_at", "access_hash", "refresh_hash", "previous_refresh_hash"
        ),
        body="body",
    )

    async def put_mcp_request(self, record: McpAuthRequest) -> None:
        pool = await self._ready()
        table = self.MCP_REQUEST_TABLE
        await pool.execute(
            f"{table.insert()} ON CONFLICT (id) DO UPDATE SET {table.set_from_excluded(keep=('id',))}",
            *table.values(record),
        )

    async def get_mcp_request(self, request_id: str) -> McpAuthRequest | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.MCP_REQUEST_TABLE.column_list()} FROM mcp_auth_requests WHERE id = $1", request_id)
        return self.MCP_REQUEST_TABLE.from_row(row) if row else None

    async def take_mcp_request_by_code(self, code_hash: str) -> McpAuthRequest | None:
        if not code_hash:
            return None
        pool = await self._ready()
        # One-shot: a code is answered once, whoever presents it second.
        row = await pool.fetchrow(
            "DELETE FROM mcp_auth_requests WHERE id = ("
            "  SELECT id FROM mcp_auth_requests WHERE code_hash = $1 LIMIT 1 FOR UPDATE) "
            f"RETURNING {self.MCP_REQUEST_TABLE.column_list()}",
            code_hash,
        )
        return self.MCP_REQUEST_TABLE.from_row(row) if row else None

    async def delete_mcp_request(self, request_id: str) -> None:
        pool = await self._ready()
        await pool.execute("DELETE FROM mcp_auth_requests WHERE id = $1", request_id)

    async def save_mcp_grant(self, record: McpGrant) -> None:
        pool = await self._ready()
        table = self.MCP_GRANT_TABLE
        await pool.execute(
            f"{table.insert()} ON CONFLICT (id) DO UPDATE SET {table.set_from_excluded(keep=('id',))}",
            *table.values(record),
        )

    async def replace_mcp_grant(self, record: McpGrant, *, expected_refresh_hash: str) -> bool:
        pool = await self._ready()
        # A rotation holds only while the refresh token is still the one the
        # caller saw: two refreshes with one token get one new grant.
        table = self.MCP_GRANT_TABLE
        values = table.values(record)
        replaced = await pool.fetchval(
            f"UPDATE mcp_grants SET {table.set_from_params()} "
            f"WHERE id = ${len(values) + 1} AND refresh_hash = ${len(values) + 2} RETURNING id",
            *values, record.id, expected_refresh_hash,
        )
        return replaced is not None

    async def get_mcp_grant_by_access(self, access_hash: str) -> McpGrant | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.MCP_GRANT_TABLE.column_list()} FROM mcp_grants WHERE access_hash = $1", access_hash)
        return self.MCP_GRANT_TABLE.from_row(row) if row else None

    async def get_mcp_grant_by_refresh(self, refresh_hash: str) -> McpGrant | None:
        if not refresh_hash:
            return None
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.MCP_GRANT_TABLE.column_list()} FROM mcp_grants WHERE refresh_hash = $1 OR previous_refresh_hash = $1 LIMIT 1",
            refresh_hash,
        )
        return self.MCP_GRANT_TABLE.from_row(row) if row else None

    async def mcp_grants_of(self, subject: str) -> list[McpGrant]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.MCP_GRANT_TABLE.column_list()} FROM mcp_grants WHERE subject = $1 ORDER BY signed_in_at", subject
        )
        return [self.MCP_GRANT_TABLE.from_row(row) for row in rows]

    async def delete_mcp_grant(self, grant_id: str) -> None:
        pool = await self._ready()
        await pool.execute("DELETE FROM mcp_grants WHERE id = $1", grant_id)

    async def purge_mcp_auth(self, now: str) -> int:
        pool = await self._ready()
        async with pool.acquire() as conn, conn.transaction():
            gone = affected_rows(await conn.execute("DELETE FROM mcp_auth_requests WHERE expires_at <= $1", now))
            gone += affected_rows(await conn.execute("DELETE FROM mcp_grants WHERE expires_at <= $1", now))
        return gone
