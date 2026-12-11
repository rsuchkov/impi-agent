"""The LeaseStore facet of the PostgreSQL store.

One table, one row per lease name. Taking a lease is one statement: an INSERT
that, when the name is taken, becomes an UPDATE only if the lease is "mine, or
lapsed". The row is locked for that decision, so two processes asking at once
get one yes. Times are the store's ISO strings, which order as text.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from crucible.store import clock
from crucible.store.postgres.base import PostgresBase


def _until(ttl_s: float) -> str:
    now = datetime.fromisoformat(clock.now_iso())
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now + timedelta(seconds=ttl_s)).isoformat()


class PostgresLeaseMixin(PostgresBase):
    async def acquire_lease(self, name: str, owner: str, *, ttl_s: float) -> bool:
        pool = await self._ready()
        taken = await pool.fetchval(
            "INSERT INTO leases (name, owner, until) VALUES ($1, $2, $3) "
            "ON CONFLICT (name) DO UPDATE SET owner = excluded.owner, until = excluded.until "
            "WHERE leases.owner = excluded.owner OR leases.until < $4 "
            "RETURNING name",
            name, owner, _until(ttl_s), clock.now_iso(),
        )
        return taken is not None

    async def release_lease(self, name: str, owner: str) -> None:
        pool = await self._ready()
        await pool.execute("DELETE FROM leases WHERE name = $1 AND owner = $2", name, owner)
