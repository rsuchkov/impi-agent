# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the MCP gateway's authorization server issues — the McpGrantStore
facet of the relational store: authorizations in progress and the grants they
came to, keyed by digests of the tokens, never the tokens."""

from dataclasses import asdict, fields

from sqlalchemy import Column, Index, Row, Table, delete, or_, select, text, update

from crucible.ports.mcp_grants import McpAuthRequest, McpGrant
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul, upsert
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, metadata

mcp_auth_requests = Table(
    "mcp_auth_requests", metadata,
    Column("id", KEY, primary_key=True),
    Column("client", LONG_TEXT, nullable=False),
    Column("redirect_uri", LONG_TEXT, nullable=False),
    Column("code_challenge", LONG_TEXT, nullable=False),
    Column("scope", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("resource", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("state", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("expires_at", LONG_TEXT, nullable=False),
    Column("secret", LONG_TEXT, nullable=False),
    Column("subject", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("username", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("code_hash", KEY, nullable=False, server_default=text("('')")),
    Column("code_expires_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("browser_hash", LONG_TEXT, nullable=False, server_default=text("('')")),
    Index("idx_mcp_auth_requests_code", "code_hash"),
)

mcp_grants = Table(
    "mcp_grants", metadata,
    Column("id", KEY, primary_key=True),
    Column("subject", KEY, nullable=False),
    Column("username", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("client", LONG_TEXT, nullable=False),
    Column("scope", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("signed_in_at", ISO, nullable=False),
    Column("expires_at", LONG_TEXT, nullable=False),
    Column("access_hash", KEY, nullable=False),
    Column("access_expires_at", LONG_TEXT, nullable=False),
    Column("refresh_hash", KEY, nullable=False),
    Column("previous_refresh_hash", KEY, nullable=False, server_default=text("('')")),
    Column("refreshed_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Index("idx_mcp_grants_access", "access_hash", unique=True),
    Index("idx_mcp_grants_subject", "subject", "signed_in_at"),
    Index("idx_mcp_grants_refresh", "refresh_hash"),
    Index("idx_mcp_grants_previous", "previous_refresh_hash"),
)

_REQUEST_FIELDS = tuple(f.name for f in fields(McpAuthRequest))
_REQUEST_COLUMNS = [mcp_auth_requests.c[name] for name in _REQUEST_FIELDS]
_GRANT_FIELDS = tuple(f.name for f in fields(McpGrant))
_GRANT_COLUMNS = [mcp_grants.c[name] for name in _GRANT_FIELDS]


def _request(row: Row) -> McpAuthRequest:
    return McpAuthRequest(**dict(zip(_REQUEST_FIELDS, row, strict=True)))


def _grant(row: Row) -> McpGrant:
    return McpGrant(**dict(zip(_GRANT_FIELDS, row, strict=True)))


class McpGrantStoreMixin(SqlBase):
    """The McpGrantStore facet of the relational store."""

    async def put_mcp_request(self, record: McpAuthRequest) -> None:
        values = asdict(record)
        check_no_nul(self._engine, "mcp_auth_requests", values)
        async with self._begin() as connection:
            await connection.execute(upsert(self._engine, mcp_auth_requests, values, ("id",)))

    async def get_mcp_request(self, request_id: str) -> McpAuthRequest | None:
        async with self._connect() as connection:
            row = (
                await connection.execute(select(*_REQUEST_COLUMNS).where(mcp_auth_requests.c.id == request_id))
            ).first()
        return _request(row) if row is not None else None

    async def take_mcp_request_by_code(self, code_hash: str) -> McpAuthRequest | None:
        if not code_hash:
            return None
        async with self._begin() as connection:
            row = (
                await connection.execute(select(*_REQUEST_COLUMNS).where(mcp_auth_requests.c.code_hash == code_hash))
            ).first()
            if row is None:
                return None
            request = _request(row)
            # A code is spent once: of two exchanges that both read it, only
            # the one whose DELETE removed the request gets it.
            taken = await connection.execute(delete(mcp_auth_requests).where(mcp_auth_requests.c.id == request.id))
        return request if taken.rowcount == 1 else None

    async def delete_mcp_request(self, request_id: str) -> None:
        async with self._begin() as connection:
            await connection.execute(delete(mcp_auth_requests).where(mcp_auth_requests.c.id == request_id))

    async def save_mcp_grant(self, record: McpGrant) -> None:
        values = asdict(record)
        check_no_nul(self._engine, "mcp_grants", values)
        async with self._begin() as connection:
            await connection.execute(upsert(self._engine, mcp_grants, values, ("id",)))

    async def replace_mcp_grant(self, record: McpGrant, *, expected_refresh_hash: str) -> bool:
        values = {name: value for name, value in asdict(record).items() if name != "id"}
        check_no_nul(self._engine, "mcp_grants", values)
        async with self._begin() as connection:
            result = await connection.execute(
                update(mcp_grants)
                .where(mcp_grants.c.id == record.id, mcp_grants.c.refresh_hash == expected_refresh_hash)
                .values(**values)
            )
        return result.rowcount == 1

    async def get_mcp_grant_by_access(self, access_hash: str) -> McpGrant | None:
        async with self._connect() as connection:
            row = (
                await connection.execute(select(*_GRANT_COLUMNS).where(mcp_grants.c.access_hash == access_hash))
            ).first()
        return _grant(row) if row is not None else None

    async def get_mcp_grant_by_refresh(self, refresh_hash: str) -> McpGrant | None:
        if not refresh_hash:
            return None
        query = select(*_GRANT_COLUMNS).where(
            or_(mcp_grants.c.refresh_hash == refresh_hash, mcp_grants.c.previous_refresh_hash == refresh_hash)
        )
        async with self._connect() as connection:
            row = (await connection.execute(query)).first()
        return _grant(row) if row is not None else None

    async def mcp_grants_of(self, subject: str) -> list[McpGrant]:
        query = (
            select(*_GRANT_COLUMNS)
            .where(mcp_grants.c.subject == subject)
            .order_by(mcp_grants.c.signed_in_at, mcp_grants.c.id)
        )
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [_grant(row) for row in rows]

    async def delete_mcp_grant(self, grant_id: str) -> None:
        async with self._begin() as connection:
            await connection.execute(delete(mcp_grants).where(mcp_grants.c.id == grant_id))

    async def purge_mcp_auth(self, now: str) -> int:
        async with self._begin() as connection:
            requests = await connection.execute(delete(mcp_auth_requests).where(mcp_auth_requests.c.expires_at <= now))
            grants = await connection.execute(delete(mcp_grants).where(mcp_grants.c.expires_at <= now))
        return requests.rowcount + grants.rowcount
