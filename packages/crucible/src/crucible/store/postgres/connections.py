"""People's connected accounts and the connects they have started — the
ConnectionStore and ConnectionLinkStore facets of the PostgreSQL store.

The tokens arrive sealed and stay opaque here. The refresh lease is a column
beside the record, not in its body: claimed by an UPDATE that matches only while the record is
still the credential the caller saw and no lease runs, so of two claims at
once exactly one changes a row.
"""

from __future__ import annotations

import asyncpg

from crucible.store import clock
from crucible.store.base import ConnectionLinkRecord, ConnectionRecord
from crucible.store.postgres.base import PostgresBase, RecordTable, affected_rows


class PostgresConnectionMixin(PostgresBase):
    # -- connections ------------------------------------------------------------

    CONNECTION_TABLE = RecordTable.of(
        ConnectionRecord, "connections",
        columns=("owner", "provider", "connect_id", "version", "connected_at"), body="body",
    )
    CONNECTION_LINK_TABLE = RecordTable.of(
        ConnectionLinkRecord, "connection_links", columns=("state_digest", "expires_at"), body="body"
    )

    async def get_connection(self, owner: str, provider: str) -> ConnectionRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.CONNECTION_TABLE.column_list()} FROM connections WHERE owner = $1 AND provider = $2", owner, provider
        )
        return self.CONNECTION_TABLE.from_row(row) if row else None

    async def list_connections(self, owner: str) -> list[ConnectionRecord]:
        pool = await self._ready()
        rows = await pool.fetch(f"SELECT {self.CONNECTION_TABLE.column_list()} FROM connections WHERE owner = $1 ORDER BY provider", owner)
        return [self.CONNECTION_TABLE.from_row(row) for row in rows]

    async def list_connections_at(
        self, provider: str, *, connected_before: str | None = None
    ) -> list[ConnectionRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.CONNECTION_TABLE.column_list()} FROM connections "
            "WHERE provider = $1 AND ($2::text IS NULL OR connected_at < $2) ORDER BY connected_at, owner",
            provider, connected_before,
        )
        return [self.CONNECTION_TABLE.from_row(row) for row in rows]

    async def save_connection(self, record: ConnectionRecord) -> None:
        pool = await self._ready()
        table = self.CONNECTION_TABLE
        # A new credential starts with no refresh running: the lease goes with the old one.
        await pool.execute(
            f"{table.insert()} ON CONFLICT (owner, provider) DO UPDATE SET "
            f"{table.set_from_excluded(keep=('owner', 'provider'))}, lease_until = ''",
            *table.values(record),
        )

    async def claim_refresh(
        self, owner: str, provider: str, *, connect_id: str, version: int, now: str, until: str
    ) -> bool:
        pool = await self._ready()
        status = await pool.execute(
            "UPDATE connections SET lease_until = $1 "
            "WHERE owner = $2 AND provider = $3 AND connect_id = $4 AND version = $5 AND lease_until <= $6",
            until, owner, provider, connect_id, version, now,
        )
        return affected_rows(status) == 1

    async def release_refresh(self, owner: str, provider: str, *, connect_id: str, version: int) -> None:
        pool = await self._ready()
        await pool.execute(
            "UPDATE connections SET lease_until = '' "
            "WHERE owner = $1 AND provider = $2 AND connect_id = $3 AND version = $4",
            owner, provider, connect_id, version,
        )

    async def replace_connection(self, record: ConnectionRecord, *, expected_version: int) -> bool:
        pool = await self._ready()
        table = self.CONNECTION_TABLE
        values = table.values(record)
        n = len(values)
        status = await pool.execute(
            f"UPDATE connections SET {table.set_from_params()}, lease_until = '' "
            f"WHERE owner = ${n + 1} AND provider = ${n + 2} AND connect_id = ${n + 3} AND version = ${n + 4}",
            *values, record.owner, record.provider, record.connect_id, expected_version,
        )
        return affected_rows(status) == 1

    async def move_connection(self, owner: str, provider: str, *, to: str) -> bool:
        pool = await self._ready()
        try:
            status = await pool.execute(
                "UPDATE connections SET owner = $1 WHERE owner = $2 AND provider = $3", to, owner, provider
            )
        except asyncpg.UniqueViolationError:  # `to` already has one, and nothing moved
            return False
        return affected_rows(status) == 1

    async def delete_connection(
        self, owner: str, provider: str, *, connect_id: str | None = None, version: int | None = None
    ) -> bool:
        pool = await self._ready()
        status = await pool.execute(
            "DELETE FROM connections WHERE owner = $1 AND provider = $2 "
            "AND ($3::text IS NULL OR connect_id = $3) AND ($4::bigint IS NULL OR version = $4)",
            owner, provider, connect_id, version,
        )
        return affected_rows(status) == 1

    # -- links ----------------------------------------------------------------------

    async def put_link(self, link: ConnectionLinkRecord) -> None:
        pool = await self._ready()
        async with pool.acquire() as conn, conn.transaction():
            # Links nobody came back for go when the next one is put: nothing
            # else reads them, and a sweep of its own would be one more loop.
            await conn.execute("DELETE FROM connection_links WHERE expires_at <= $1", clock.now_iso())
            await conn.execute(self.CONNECTION_LINK_TABLE.insert(), *self.CONNECTION_LINK_TABLE.values(link))

    async def peek_link(self, state_digest: str) -> ConnectionLinkRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.CONNECTION_LINK_TABLE.column_list()} FROM connection_links WHERE state_digest = $1", state_digest
        )
        return self.CONNECTION_LINK_TABLE.from_row(row) if row else None

    async def take_link(self, state_digest: str) -> ConnectionLinkRecord | None:
        pool = await self._ready()
        # Single use: found and deleted in one statement.
        row = await pool.fetchrow(
            f"DELETE FROM connection_links WHERE state_digest = $1 RETURNING {self.CONNECTION_LINK_TABLE.column_list()}", state_digest
        )
        return self.CONNECTION_LINK_TABLE.from_row(row) if row else None
