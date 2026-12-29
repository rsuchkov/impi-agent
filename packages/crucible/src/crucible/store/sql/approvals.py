# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Windows a human left open, and the ledger of everything that was asked —
the ApprovalStore facet of the relational store.

Neither table is shaped for one consumer: they are keyed by ``(kind,
principal, scope)``, so the same two answer "may this agent run that tool" and
"may this agent use that credential" — the second asked by an application the
library knows nothing about. A window and a ledger row are the same idea
either way, and having two copies of them would be how the consumers drift
apart.

Nothing here holds a value or a capability — only a permission and a record.
"""

from dataclasses import asdict, fields

from sqlalchemy import Column, Index, Integer, Row, Table, select, text, update

from crucible.store.base import ApprovalAudit, ApprovalGrant
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, metadata

# A window, not a capability. revoked_at is '' while live: '' sorts before
# every timestamp, so "revoked" is a non-empty test rather than a NULL check.
approval_grants = Table(
    "approval_grants", metadata,
    Column("id", KEY, primary_key=True),
    Column("kind", KEY, nullable=False),
    Column("principal", KEY, nullable=False),
    Column("scope", KEY, nullable=False),
    Column("granted_by", LONG_TEXT, nullable=False),
    Column("granted_at", LONG_TEXT, nullable=False),
    Column("expires_at", ISO, nullable=False),
    Column("revoked_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("answers", LONG_TEXT, nullable=False, server_default=text("('')")),
    Index("idx_grants_live", "kind", "principal", "scope", "expires_at"),
)

# Append-only. Every request lands here, including the refused ones and the
# ones naming something that does not exist — the caller is told the same thing
# either way, so probing is only visible from this table.
approval_audit = Table(
    "approval_audit", metadata,
    # Insertion order, what breaks a tie in ``at``: it has second resolution, a
    # request and the approval answering it land inside one second routinely,
    # and the id is a random token — ordering by it would be stable but
    # arbitrary. An autoincrement key is the one insertion order every
    # database keeps.
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("id", KEY, nullable=False),
    Column("at", ISO, nullable=False),
    Column("kind", KEY, nullable=False),
    Column("principal", LONG_TEXT, nullable=False),
    Column("scope", KEY, nullable=False),
    Column("reason", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("detail", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("decision", LONG_TEXT, nullable=False),
    Column("approver", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("grant_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("request_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("duration_ms", Integer, nullable=False, server_default="0"),
    Index("idx_approval_audit_id", "id", unique=True),
)
Index("idx_audit_at", approval_audit.c.at.desc())
Index("idx_audit_scope", approval_audit.c.kind, approval_audit.c.scope, approval_audit.c.at.desc())

# Column order comes from the dataclasses, so SQL and records cannot drift.
_GRANT_FIELDS = tuple(f.name for f in fields(ApprovalGrant))
_GRANT_COLUMNS = [approval_grants.c[name] for name in _GRANT_FIELDS]
_AUDIT_FIELDS = tuple(f.name for f in fields(ApprovalAudit))
_AUDIT_COLUMNS = [approval_audit.c[name] for name in _AUDIT_FIELDS]


def _grant(row: Row) -> ApprovalGrant:
    return ApprovalGrant(**dict(zip(_GRANT_FIELDS, row, strict=True)))


def _audit(row: Row) -> ApprovalAudit:
    return ApprovalAudit(**dict(zip(_AUDIT_FIELDS, row, strict=True)))


def _live(now: str) -> list:
    return [approval_grants.c.revoked_at == "", approval_grants.c.expires_at > now]


class ApprovalStoreMixin(SqlBase):
    """The ApprovalStore facet of the relational store."""

    # -- windows --------------------------------------------------------------

    async def create_grant(self, grant: ApprovalGrant) -> None:
        values = asdict(grant)
        check_no_nul(self._engine, "approval_grants", values)
        async with self._begin() as connection:
            await connection.execute(approval_grants.insert().values(**values))

    async def live_grant(self, kind: str, principal: str, scope: str, *, now: str) -> ApprovalGrant | None:
        query = (
            select(*_GRANT_COLUMNS)
            .where(
                approval_grants.c.kind == kind,
                approval_grants.c.principal == principal,
                approval_grants.c.scope == scope,
                *_live(now),
            )
            # The newest wins: asking again before the old window closes
            # extends the permission rather than being ignored.
            .order_by(approval_grants.c.expires_at.desc(), approval_grants.c.id.desc())
            .limit(1)
        )
        async with self._connect() as connection:
            row = (await connection.execute(query)).first()
        return _grant(row) if row is not None else None

    async def take_grant(self, kind: str, principal: str, scope: str, *, now: str) -> ApprovalGrant | None:
        covering = (
            select(*_GRANT_COLUMNS)
            .where(
                approval_grants.c.kind == kind,
                approval_grants.c.principal == principal,
                approval_grants.c.scope == scope,
                *_live(now),
            )
            .order_by(approval_grants.c.expires_at, approval_grants.c.id)
        )
        async with self._connect() as connection:
            rows = (await connection.execute(covering)).all()
        for row in rows:
            # Single use across replicas: of two takes that both read the
            # grant, only the one whose UPDATE closed it gets it; the other
            # tries the next, if there is one.
            async with self._begin() as connection:
                taken = await connection.execute(
                    update(approval_grants)
                    .where(approval_grants.c.id == row.id, *_live(now))
                    .values(revoked_at=now)
                )
            if taken.rowcount == 1:
                return _grant(row)
        return None

    async def list_grants(self, *, now: str, kind: str = "", include_dead: bool = False) -> list[ApprovalGrant]:
        query = select(*_GRANT_COLUMNS)
        if kind:
            query = query.where(approval_grants.c.kind == kind)
        if not include_dead:
            query = query.where(*_live(now))
        query = query.order_by(approval_grants.c.granted_at.desc(), approval_grants.c.id.desc())
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [_grant(row) for row in rows]

    async def revoke_grant(self, grant_id: str, *, now: str) -> bool:
        async with self._begin() as connection:
            result = await connection.execute(
                update(approval_grants)
                .where(approval_grants.c.id == grant_id, approval_grants.c.revoked_at == "")
                .values(revoked_at=now)
            )
        return result.rowcount == 1

    async def revoke_scope(self, kind: str, scope: str, *, now: str) -> int:
        """Close every window over one scope — what deleting the thing the
        windows point at has to do, or an agent keeps reaching something whose
        permission is gone."""
        async with self._begin() as connection:
            result = await connection.execute(
                update(approval_grants)
                .where(
                    approval_grants.c.kind == kind,
                    approval_grants.c.scope == scope,
                    approval_grants.c.revoked_at == "",
                )
                .values(revoked_at=now)
            )
        return result.rowcount

    # -- ledger ---------------------------------------------------------------

    async def record_decision(self, record: ApprovalAudit) -> None:
        values = asdict(record)
        check_no_nul(self._engine, "approval_audit", values)
        async with self._begin() as connection:
            await connection.execute(approval_audit.insert().values(**values))

    async def list_audit(
        self, *, limit: int = 50, kind: str = "", principal: str = "", scope: str = ""
    ) -> list[ApprovalAudit]:
        query = select(*_AUDIT_COLUMNS)
        for name, value in (("kind", kind), ("principal", principal), ("scope", scope)):
            if value:
                query = query.where(approval_audit.c[name] == value)
        query = query.order_by(approval_audit.c.at.desc(), approval_audit.c.seq.desc()).limit(limit)
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [_audit(row) for row in rows]
