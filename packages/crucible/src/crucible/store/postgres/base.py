"""Shared plumbing for the PostgreSQL backend: the connection pool, the schema
brought up to date on first use, and how a record maps to its table.

The pool is made on the first operation, not in ``__init__``: the store is
built during composition, before there is an event loop to connect on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any, Generic, TypeVar, get_type_hints

import asyncpg

from crucible.store.postgres.schema_versions import load_migrations, migrate

T = TypeVar("T")

log = logging.getLogger(__name__)


# Lowercase, as Postgres folds an unquoted name, and at most 63 bytes, past
# which Postgres silently truncates it.
PLAIN_SQL_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")

# The Postgres type of a body field that ``merge`` writes by SQL.
SQL_TYPE_OF_FIELD_TYPE: dict[type, str] = {str: "text", int: "bigint", float: "double precision", bool: "boolean"}


def quote_identifier(name: str) -> str:
    """Quoted, so a reserved word (``user``, ``to``) stays a name."""
    if not PLAIN_SQL_NAME.fullmatch(name):
        raise ValueError(f"{name!r} is not a plain SQL name: lowercase letters, digits and _, at most 63")
    return f'"{name}"'


def holds_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, Mapping):
        return any(holds_nul(key) or holds_nul(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(holds_nul(item) for item in value)
    return False


@dataclass(frozen=True)
class RecordTable(Generic[T]):
    """How a record maps to its table: ``columns`` are the fields queries
    filter, order, claim or sum on; every other field goes in the JSONB
    ``body`` column, so a new field needs no migration. Without ``body`` every
    field is a column.

    Made with ``of``, which checks every name, so the SQL its methods build
    holds only checked names; values always go as parameters.
    """

    record_type: type[T]
    table_name: str
    columns: tuple[str, ...]
    body: str
    body_fields: tuple[str, ...]
    plain_field_types: Mapping[str, type]

    @classmethod
    def of(
        cls, record_type: type[T], table_name: str, *, columns: Sequence[str] = (), body: str = ""
    ) -> RecordTable[T]:
        record_name = record_type.__name__
        field_names = tuple(record_field.name for record_field in fields(record_type))  # type: ignore[arg-type]
        if columns and not body:
            raise ValueError(f"{table_name}: columns are chosen only when the rest goes in a body column")
        if unknown := set(columns) - set(field_names):
            raise ValueError(f"{table_name}: {', '.join(sorted(unknown))} is not a field of {record_name}")
        if len(set(columns)) != len(columns):
            raise ValueError(f"{table_name}: a column is named twice")
        if body in field_names:
            raise ValueError(f"{table_name}: the body column {body!r} is also a field of {record_name}")
        # Body field names are checked too: merge writes them into SQL as JSON keys.
        for name in (table_name, *field_names, *([body] if body else [])):
            quote_identifier(name)

        column_names = tuple(columns) if body else field_names
        type_hints = get_type_hints(record_type)
        return cls(
            record_type=record_type,
            table_name=table_name,
            columns=column_names,
            body=body,
            body_fields=tuple(name for name in field_names if name not in column_names),
            plain_field_types={
                name: type_hints[name] for name in field_names if type_hints.get(name) in SQL_TYPE_OF_FIELD_TYPE
            },
        )

    @property
    def stored_columns(self) -> tuple[str, ...]:
        """In the order ``values`` returns them."""
        return (*self.columns, self.body) if self.body else tuple(self.columns)

    def column_list(self, *columns: str) -> str:
        """The quoted column list for SELECT, RETURNING or INSERT: every stored
        column, which ``from_row`` needs, unless ``columns`` names fewer."""
        self.check_columns(columns)
        return ", ".join(quote_identifier(name) for name in columns or self.stored_columns)

    def insert(self) -> str:
        """INSERT of a whole record; ``values`` gives its parameters."""
        placeholders = [f"${number}" for number in range(1, len(self.columns) + 1)]
        if self.body:
            placeholders.append(f"${len(self.columns) + 1}::jsonb")
        return f"INSERT INTO {quote_identifier(self.table_name)} ({self.column_list()}) VALUES ({', '.join(placeholders)})"

    def values(self, record: T) -> tuple[Any, ...]:
        """The parameters for ``insert``. A NUL character is refused here, with
        the table and field named: Postgres cannot store it in TEXT or JSONB."""
        value_of_field = {name: getattr(record, name) for name in (*self.columns, *self.body_fields)}
        if fields_with_nul := [name for name, value in value_of_field.items() if holds_nul(value)]:
            raise ValueError(
                f"{self.table_name}: {', '.join(fields_with_nul)} holds a NUL character, which Postgres cannot store"
            )
        params = tuple(value_of_field[column] for column in self.columns)
        if self.body:
            body_content = {name: value_of_field[name] for name in self.body_fields}
            params += (json.dumps(body_content, allow_nan=False),)  # JSON has no NaN
        return params

    def set_from_params(self) -> str:
        """SET for the whole record from ``values``' parameters ($1...). The key
        is set too, so every parameter is used."""
        return ", ".join(
            f"{quote_identifier(column)} = ${number}{'::jsonb' if column == self.body else ''}"
            for number, column in enumerate(self.stored_columns, 1)
        )

    def set_from_excluded(self, *, keep: Sequence[str] = ()) -> str:
        """ON CONFLICT DO UPDATE's SET from the proposed row, except ``keep``."""
        self.check_columns(keep)
        return ", ".join(
            f"{quote_identifier(column)} = excluded.{quote_identifier(column)}"
            for column in self.stored_columns
            if column not in keep
        )

    def merge(self, first_param: int, *field_names: str, unless_empty: bool = False) -> str:
        """SET that writes ``field_names`` into the body from parameters
        numbered from ``first_param``, leaving other body fields as they are.
        With ``unless_empty``, an empty string keeps the stored value."""
        if not self.body:
            raise ValueError(f"{self.table_name} has no body column")
        if unknown := [
            name for name in field_names if name not in self.body_fields or name not in self.plain_field_types
        ]:
            raise ValueError(f"{self.table_name}: {', '.join(unknown)} is not a body field of a plain type")
        if unless_empty and any(self.plain_field_types[name] is not str for name in field_names):
            raise ValueError(f"{self.table_name}: only a text field can be kept when empty")

        key_value_pairs = []
        for param_number, name in enumerate(field_names, first_param):
            value = f"${param_number}::{SQL_TYPE_OF_FIELD_TYPE[self.plain_field_types[name]]}"
            if unless_empty:
                value = f"NULLIF({value}, '')"
            key_value_pairs.append(f"'{name}', {value}")  # name was checked by quote_identifier
        new_fields = f"jsonb_build_object({', '.join(key_value_pairs)})"
        if unless_empty:
            new_fields = f"jsonb_strip_nulls({new_fields})"
        body = quote_identifier(self.body)
        # Qualified: inside ON CONFLICT DO UPDATE, the proposed row has a body too.
        return f"{body} = {quote_identifier(self.table_name)}.{body} || {new_fields}"

    def check_columns(self, names: Sequence[str]) -> None:
        if unknown := set(names) - set(self.stored_columns):
            raise ValueError(f"{self.table_name}: {', '.join(sorted(unknown))} is not a column")

    def from_row(self, row: Mapping[str, Any]) -> T:
        """A body field this record lacks (a newer engine wrote it) is skipped;
        a missing one takes the record's default; a wrong type is refused."""
        value_of_field = {column: row[column] for column in self.columns}
        if self.body:
            body_content = json.loads(row[self.body])
            if not isinstance(body_content, dict):
                raise ValueError(
                    f"{self.table_name}: the {self.body} column holds {type(body_content).__name__}, not an object"
                )
            for name in self.body_fields:
                if name not in body_content:
                    continue
                value = body_content[name]
                if not self.has_field_type(name, value):
                    raise ValueError(
                        f"{self.table_name}: {name} in the {self.body} column is {type(value).__name__}, "
                        f"not {self.plain_field_types[name].__name__}"
                    )
                value_of_field[name] = value
        return self.record_type(**value_of_field)

    def has_field_type(self, name: str, value: Any) -> bool:
        expected_type = self.plain_field_types.get(name)
        if expected_type is None:
            return True
        if expected_type is float:  # a float field may hold a whole number, which JSON reads back as int
            return type(value) in (int, float)
        return type(value) is expected_type


def affected_rows(status: str) -> int:
    """From asyncpg's command status: ``"DELETE 3"``, ``"INSERT 0 1"``."""
    return int(status.rsplit(" ", 1)[1])


class PostgresBase:
    """Holds the pool, and brings the schema up to date once, on first use."""

    # One idle connection is enough for an engine at rest; the ceiling bounds
    # what one process asks of a shared server.
    POOL_MIN_SIZE = 1
    POOL_MAX_SIZE = 10

    def __init__(self, url: str, database: str) -> None:
        self._url = url
        self._database = database
        self._pool: asyncpg.Pool | None = None
        self._pool_lock = asyncio.Lock()
        self._migrated = False

    async def _ready(self) -> asyncpg.Pool:
        pool = await self._connected()
        if self._migrated:
            return pool
        async with self._pool_lock:
            if not self._migrated:
                migrations = load_migrations()
                async with pool.acquire() as connection:
                    version_before, version_after = await migrate(connection, migrations)
                if version_after > len(migrations):
                    log.warning(
                        "the inventory's schema is at version %d, newer than this engine knows (%d); "
                        "running on it, since migrations only add", version_after, len(migrations),
                    )
                elif version_after != version_before:
                    log.info("inventory schema migrated from version %d to %d", version_before, version_after)
                self._migrated = True
        return pool

    async def _connected(self) -> asyncpg.Pool:
        """The pool, without migrating the schema."""
        if self._pool is not None:
            return self._pool
        async with self._pool_lock:
            if self._pool is None:
                self._pool = await asyncpg.create_pool(
                    self._url,
                    database=self._database or None,  # None leaves it to the URL
                    min_size=self.POOL_MIN_SIZE,
                    max_size=self.POOL_MAX_SIZE,
                )
        return self._pool

    async def migrate_schema(self, to: int | None = None) -> tuple[int, int]:
        """Move the schema to version ``to`` (the newest when None); returns
        (version before, version after). For an operator's command: an engine
        already running is not told about a move back."""
        pool = await self._connected()
        async with pool.acquire() as connection:
            return await migrate(connection, load_migrations(), to=to)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
