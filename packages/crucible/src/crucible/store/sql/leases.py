# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The LeaseStore facet of the relational store.

One table, one row per lease name. The compare-and-swap is one UPDATE whose
WHERE says "free, lapsed, or already mine"; failing that, an INSERT, which a
unique key lets only one racer win. Times are the store's ISO strings, which
order as text.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import Column, Table, delete, or_, update

from crucible.store import clock
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import lost_race
from crucible.store.sql.schema import ISO, KEY, metadata

leases = Table(
    "leases", metadata,
    Column("name", KEY, primary_key=True),
    Column("owner", KEY, nullable=False),
    Column("until", ISO, nullable=False),  # lapsed when in the past
)


def _until(ttl_s: float) -> str:
    now = datetime.fromisoformat(clock.now_iso())
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now + timedelta(seconds=ttl_s)).isoformat()


class LeaseStoreMixin(SqlBase):
    async def acquire_lease(self, name: str, owner: str, *, ttl_s: float) -> bool:
        now, until = clock.now_iso(), _until(ttl_s)
        async with self._begin() as connection:
            taken = await connection.execute(
                update(leases)
                .where(leases.c.name == name, or_(leases.c.owner == owner, leases.c.until < now))
                .values(owner=owner, until=until)
            )
            if taken.rowcount == 1:
                return True
        try:
            async with self._begin() as connection:
                await connection.execute(leases.insert().values(name=name, owner=owner, until=until))
        except Exception as exc:
            if lost_race(exc):  # somebody holds it, and it has not lapsed
                return False
            raise
        return True

    async def release_lease(self, name: str, owner: str) -> None:
        async with self._begin() as connection:
            await connection.execute(delete(leases).where(leases.c.name == name, leases.c.owner == owner))
