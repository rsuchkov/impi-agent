"""ward's own file: who may ask for which secret, and on what terms.

Everything else in this database is the library's — sessions, the interactions a
click resolves, the windows and the ledger a human's answers land in. Policies
are not: a subject list and an approval mode are ideas only a secret has, a tool
gate has no notion of "which agents may", and the engine has no business
carrying a table it never reads. So the facet lives here and is mixed into the
library's store through the hook it leaves for exactly this.

No value is stored here, only permission. Values live in the backend.
"""

from dataclasses import dataclass, fields
from pathlib import Path
from typing import Protocol

from sqlalchemy import (
    Column,
    Connection,
    Integer,
    MetaData,
    Table,
    delete,
    inspect,
    select,
    text,
)

from crucible.store.sql import SqlStore, sqlite_url
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul, upsert
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, WORD
from ward.autorules import decode


@dataclass(frozen=True)
class SecretPolicyRecord:
    """Who may ask for a secret, and on what terms.

    This is the whole authorization model: a secret with no policy is reachable
    by nobody, and ``subjects`` is an explicit allowlist rather than a deny-list,
    so a new agent starts with access to nothing. ``max_grant_s`` is the ceiling
    on a "leave it open for a while" answer — 0 means no window may be opened at
    all and every single use is asked about."""

    name: str
    approval: str  # APPROVAL_ALWAYS | APPROVAL_NEVER, from wardline.wire
    max_grant_s: int
    subjects: str  # CSV of agent names; "" = nobody
    description: str
    created_at: str
    updated_at: str
    # Commands this secret may be taken for without asking anyone, encoded by
    # `autorules.encode` — "" means every use is asked about. A rule narrows the
    # automatic case; it never widens who may ask, which is `subjects` above.
    auto_commands: str = ""

    def allows(self, agent: str) -> bool:
        return agent in {s.strip() for s in self.subjects.split(",") if s.strip()}

    @property
    def rules(self) -> tuple[tuple[str, ...], ...]:
        return decode(self.auto_commands)


class SecretPolicyStore(Protocol):
    """What the broker and the operator routes need of the policies. A Protocol
    so the broker's tests can hand it a dictionary instead of a file."""

    async def get_policy(self, name: str) -> SecretPolicyRecord | None: ...

    async def list_policies(self) -> list[SecretPolicyRecord]: ...

    async def put_policy(self, policy: SecretPolicyRecord) -> None: ...

    async def delete_policy(self, name: str) -> bool: ...


# ward's own tables, apart from the library's MetaData: the library's
# revisions never touch them, and they are made after the library's are.
ward_metadata = MetaData()

secret_policies = Table(
    "secret_policies",
    ward_metadata,
    Column("name", KEY, primary_key=True),
    Column("approval", WORD, nullable=False),
    Column("max_grant_s", Integer, nullable=False, server_default="0"),
    Column("subjects", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("description", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("created_at", ISO, nullable=False),  # UTC ISO8601 (seconds): string order is time order
    Column("updated_at", ISO, nullable=False),
    Column("auto_commands", LONG_TEXT, nullable=False, server_default=text("('')")),
)

# Column order comes from the dataclass, so the table and the record cannot drift.
_POLICY_FIELDS = tuple(f.name for f in fields(SecretPolicyRecord))


def _policy(row: object) -> SecretPolicyRecord:
    return SecretPolicyRecord(**{name: getattr(row, name) for name in _POLICY_FIELDS})


class SecretPolicyStoreMixin(SqlBase):
    """The SecretPolicyStore facet of the relational store."""

    def _create_policy_tables(self, connection: Connection) -> None:
        ward_metadata.create_all(connection, checkfirst=True)
        # Empty is "ask every time", so a policy written before rules existed
        # keeps behaving exactly as it did.
        columns = {column["name"] for column in inspect(connection).get_columns("secret_policies")}
        if "auto_commands" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE secret_policies ADD COLUMN auto_commands TEXT NOT NULL DEFAULT ''"
            )

    async def get_policy(self, name: str) -> SecretPolicyRecord | None:
        async with self._connect() as connection:
            row = (await connection.execute(select(secret_policies).where(secret_policies.c.name == name))).first()
        return _policy(row) if row else None

    async def list_policies(self) -> list[SecretPolicyRecord]:
        async with self._connect() as connection:
            rows = (await connection.execute(select(secret_policies).order_by(secret_policies.c.name))).all()
        return [_policy(row) for row in rows]

    async def put_policy(self, policy: SecretPolicyRecord) -> None:
        # Upsert on the name: the operator CLI is the only writer and is
        # expected to be idempotent, and created_at must survive an edit.
        values = {name: getattr(policy, name) for name in _POLICY_FIELDS}
        check_no_nul(self._engine, "secret_policies", values)
        statement = upsert(
            self._engine, secret_policies, values, keys=("name",), keep=("created_at",)
        )
        async with self._begin() as connection:
            await connection.execute(statement)

    async def delete_policy(self, name: str) -> bool:
        async with self._begin() as connection:
            result = await connection.execute(delete(secret_policies).where(secret_policies.c.name == name))
        return result.rowcount == 1


class WardStore(SqlStore, SecretPolicyStoreMixin):
    """ward's database: the library's store plus the policies.

    The library's half is not decoration — the windows and the ledger are where
    a human's answer is recorded, and the interactions tables are how a click
    finds the request it answers. What ward adds is the one thing the engine
    must not have.
    """

    def __init__(self, path: Path) -> None:
        super().__init__(sqlite_url(path))

    def _create_app_tables(self, connection: Connection) -> None:
        self._create_policy_tables(connection)
