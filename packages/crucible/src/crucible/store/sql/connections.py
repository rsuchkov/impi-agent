# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""People's connected accounts and the connects they have started — the
ConnectionStore and ConnectionLinkStore facets of the relational store.

The tokens arrive sealed and stay opaque here. The refresh lease is a column
beside the record: claimed by an UPDATE that matches only while the record is
still the credential the caller saw and no lease runs, so of two claims at
once exactly one changes a row.
"""

from dataclasses import asdict, fields

from sqlalchemy import (
    Column,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Row,
    Table,
    delete,
    select,
    text,
    update,
)

from crucible.store import clock
from crucible.store.base import ConnectionLinkRecord, ConnectionRecord
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul, lost_race, upsert
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, metadata

# One per person and provider — the primary key is what holds that, a move
# included. lease_until is '' while nobody refreshes: '' sorts before every
# timestamp, so a lapsed lease and none read alike.
connections = Table(
    "connections", metadata,
    Column("owner", KEY, nullable=False),
    Column("provider", KEY, nullable=False),
    Column("access_sealed", LONG_TEXT, nullable=False),
    Column("refresh_sealed", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("expires_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("account_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("account_username", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("account_name", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("account_email", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("scope", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("connect_id", LONG_TEXT, nullable=False),
    Column("version", Integer, nullable=False, server_default="0"),
    Column("connected_at", ISO, nullable=False, server_default=text("('')")),
    Column("account_extra", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("renewed_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("lease_until", LONG_TEXT, nullable=False, server_default=text("('')")),
    PrimaryKeyConstraint("owner", "provider"),
    # The application lists a provider's connections, oldest connect first.
    Index("idx_connections_provider", "provider", "connected_at"),
)

# Single use, short-lived; keyed by a digest of the state, never the state.
connection_links = Table(
    "connection_links", metadata,
    Column("state_digest", KEY, primary_key=True),
    Column("owner", LONG_TEXT, nullable=False),
    Column("provider", LONG_TEXT, nullable=False),
    Column("verifier_sealed", LONG_TEXT, nullable=False),
    Column("expires_at", ISO, nullable=False),
    Column("return_to", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("sign_in", Integer, nullable=False, server_default="0"),
    Index("idx_connection_links_expires", "expires_at"),
)

# Column order comes from the dataclasses, so SQL and records cannot drift.
_FIELDS = tuple(f.name for f in fields(ConnectionRecord))
_COLUMNS = [connections.c[name] for name in _FIELDS]
_LINK_FIELDS = tuple(f.name for f in fields(ConnectionLinkRecord))
_LINK_COLUMNS = [connection_links.c[name] for name in _LINK_FIELDS]


def _record(row: Row) -> ConnectionRecord:
    return ConnectionRecord(**dict(zip(_FIELDS, row, strict=True)))


def _link(row: Row) -> ConnectionLinkRecord:
    values = dict(zip(_LINK_FIELDS, row, strict=True))
    values["sign_in"] = bool(values["sign_in"])
    return ConnectionLinkRecord(**values)


def _the_pair(owner: str, provider: str) -> list:
    return [connections.c.owner == owner, connections.c.provider == provider]


class ConnectionStoreMixin(SqlBase):
    """The ConnectionStore and ConnectionLinkStore facets of the relational store."""

    # -- connections ------------------------------------------------------------

    async def get_connection(self, owner: str, provider: str) -> ConnectionRecord | None:
        async with self._connect() as connection:
            row = (await connection.execute(select(*_COLUMNS).where(*_the_pair(owner, provider)))).first()
        return _record(row) if row is not None else None

    async def list_connections(self, owner: str) -> list[ConnectionRecord]:
        query = select(*_COLUMNS).where(connections.c.owner == owner).order_by(connections.c.provider)
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [_record(row) for row in rows]

    async def list_connections_at(
        self, provider: str, *, connected_before: str | None = None
    ) -> list[ConnectionRecord]:
        query = select(*_COLUMNS).where(connections.c.provider == provider)
        if connected_before is not None:
            query = query.where(connections.c.connected_at < connected_before)
        query = query.order_by(connections.c.connected_at, connections.c.owner)
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [_record(row) for row in rows]

    async def save_connection(self, record: ConnectionRecord) -> None:
        values = {**asdict(record), "lease_until": ""}
        check_no_nul(self._engine, "connections", values)
        async with self._begin() as connection:
            await connection.execute(upsert(self._engine, connections, values, ("owner", "provider")))

    async def claim_refresh(
        self, owner: str, provider: str, *, connect_id: str, version: int, now: str, until: str
    ) -> bool:
        async with self._begin() as connection:
            result = await connection.execute(
                update(connections)
                .where(
                    *_the_pair(owner, provider),
                    connections.c.connect_id == connect_id,
                    connections.c.version == version,
                    connections.c.lease_until <= now,
                )
                .values(lease_until=until)
            )
        return result.rowcount == 1

    async def release_refresh(self, owner: str, provider: str, *, connect_id: str, version: int) -> None:
        async with self._begin() as connection:
            await connection.execute(
                update(connections)
                .where(*_the_pair(owner, provider), connections.c.connect_id == connect_id, connections.c.version == version)
                .values(lease_until="")
            )

    async def replace_connection(self, record: ConnectionRecord, *, expected_version: int) -> bool:
        values = {**asdict(record), "lease_until": ""}
        check_no_nul(self._engine, "connections", values)
        async with self._begin() as connection:
            result = await connection.execute(
                update(connections)
                .where(
                    *_the_pair(record.owner, record.provider),
                    connections.c.connect_id == record.connect_id,
                    connections.c.version == expected_version,
                )
                .values(**values)
            )
        return result.rowcount == 1

    async def move_connection(self, owner: str, provider: str, *, to: str) -> bool:
        try:
            async with self._begin() as connection:
                taken = (
                    await connection.execute(select(connections.c.owner).where(*_the_pair(to, provider)))
                ).first()
                if taken is not None:
                    return False
                # One UPDATE of the key: the same row — grant, version and lease
                # — under its new owner, never a copy beside the old one.
                result = await connection.execute(
                    update(connections).where(*_the_pair(owner, provider)).values(owner=to)
                )
        except Exception as exc:
            if lost_race(exc):  # ``to`` connected the provider meanwhile
                return False
            raise
        return result.rowcount == 1

    async def delete_connection(
        self, owner: str, provider: str, *, connect_id: str | None = None, version: int | None = None
    ) -> bool:
        statement = delete(connections).where(*_the_pair(owner, provider))
        if connect_id is not None:
            statement = statement.where(connections.c.connect_id == connect_id)
        if version is not None:
            statement = statement.where(connections.c.version == version)
        async with self._begin() as connection:
            result = await connection.execute(statement)
        return result.rowcount == 1

    # -- links ----------------------------------------------------------------------

    async def put_link(self, link: ConnectionLinkRecord) -> None:
        values = {**asdict(link), "sign_in": int(link.sign_in)}
        check_no_nul(self._engine, "connection_links", values)
        async with self._begin() as connection:
            # Links nobody came back for go when the next one is put: nothing
            # else reads them, and a sweep of its own would be one more loop.
            await connection.execute(delete(connection_links).where(connection_links.c.expires_at <= clock.now_iso()))
            await connection.execute(connection_links.insert().values(**values))

    async def peek_link(self, state_digest: str) -> ConnectionLinkRecord | None:
        query = select(*_LINK_COLUMNS).where(connection_links.c.state_digest == state_digest)
        async with self._connect() as connection:
            row = (await connection.execute(query)).first()
        return _link(row) if row is not None else None

    async def take_link(self, state_digest: str) -> ConnectionLinkRecord | None:
        async with self._begin() as connection:
            row = (
                await connection.execute(
                    select(*_LINK_COLUMNS).where(connection_links.c.state_digest == state_digest)
                )
            ).first()
            if row is None:
                return None
            # Single use across replicas too: of two takes that both read the
            # link, only the one whose DELETE removed it gets it.
            taken = await connection.execute(
                delete(connection_links).where(connection_links.c.state_digest == state_digest)
            )
        return _link(row) if taken.rowcount == 1 else None
