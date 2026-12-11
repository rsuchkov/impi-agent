"""Windows a human left open, and the ledger of everything that was asked —
the ApprovalStore facet of the PostgreSQL store.

Neither table is shaped for one consumer: they are keyed by
``(kind, principal, scope)``, so the same two answer "may this agent run that
tool" and "may this agent use that credential". Nothing here holds a value or a
capability — only a permission and a record.
"""

from __future__ import annotations

from crucible.store.base import ApprovalAudit, ApprovalGrant
from crucible.store.postgres.base import PostgresBase, RecordTable, affected_rows


class PostgresApprovalMixin(PostgresBase):
    # -- windows --------------------------------------------------------------

    APPROVAL_GRANT_TABLE = RecordTable.of(
        ApprovalGrant, "approval_grants",
        columns=("id", "kind", "principal", "scope", "granted_at", "expires_at", "revoked_at"), body="body",
    )
    # The row's seq is the store's — the order rows were written in — not the record's.
    APPROVAL_AUDIT_TABLE = RecordTable.of(
        ApprovalAudit, "approval_audit", columns=("id", "at", "kind", "principal", "scope"), body="body"
    )

    async def create_grant(self, grant: ApprovalGrant) -> None:
        pool = await self._ready()
        await pool.execute(self.APPROVAL_GRANT_TABLE.insert(), *self.APPROVAL_GRANT_TABLE.values(grant))

    async def live_grant(
        self, kind: str, principal: str, scope: str, *, now: str
    ) -> ApprovalGrant | None:
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.APPROVAL_GRANT_TABLE.column_list()} FROM approval_grants "
            "WHERE kind = $1 AND principal = $2 AND scope = $3 AND revoked_at = '' AND expires_at > $4 "
            # The newest wins: asking again before the old window closes
            # extends the permission rather than being ignored.
            "ORDER BY expires_at DESC LIMIT 1",
            kind, principal, scope, now,
        )
        return self.APPROVAL_GRANT_TABLE.from_row(row) if row else None

    async def list_grants(
        self, *, now: str, kind: str = "", include_dead: bool = False
    ) -> list[ApprovalGrant]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.APPROVAL_GRANT_TABLE.column_list()} FROM approval_grants "
            "WHERE ($1 = '' OR kind = $1) AND ($2 OR (revoked_at = '' AND expires_at > $3)) "
            "ORDER BY granted_at DESC, id DESC",
            kind, include_dead, now,
        )
        return [self.APPROVAL_GRANT_TABLE.from_row(row) for row in rows]

    async def revoke_grant(self, grant_id: str, *, now: str) -> bool:
        pool = await self._ready()
        status = await pool.execute(
            "UPDATE approval_grants SET revoked_at = $1 WHERE id = $2 AND revoked_at = ''", now, grant_id
        )
        return affected_rows(status) == 1

    async def revoke_scope(self, kind: str, scope: str, *, now: str) -> int:
        """Close every window over one scope — what deleting the thing the
        windows point at has to do, or an agent keeps reaching something whose
        permission is gone."""
        pool = await self._ready()
        status = await pool.execute(
            "UPDATE approval_grants SET revoked_at = $1 WHERE kind = $2 AND scope = $3 AND revoked_at = ''",
            now, kind, scope,
        )
        return affected_rows(status)

    # -- ledger ---------------------------------------------------------------

    async def record_decision(self, record: ApprovalAudit) -> None:
        pool = await self._ready()
        await pool.execute(self.APPROVAL_AUDIT_TABLE.insert(), *self.APPROVAL_AUDIT_TABLE.values(record))

    async def list_audit(
        self, *, limit: int = 50, kind: str = "", principal: str = "", scope: str = ""
    ) -> list[ApprovalAudit]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.APPROVAL_AUDIT_TABLE.column_list()} FROM approval_audit "
            "WHERE ($1 = '' OR kind = $1) AND ($2 = '' OR principal = $2) AND ($3 = '' OR scope = $3) "
            "ORDER BY at DESC, seq DESC LIMIT $4",
            kind, principal, scope, limit,
        )
        return [self.APPROVAL_AUDIT_TABLE.from_row(row) for row in rows]
