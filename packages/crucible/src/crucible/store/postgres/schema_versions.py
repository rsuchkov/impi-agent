"""Numbered SQL migrations for the PostgreSQL schema, and ``migrate``, which
moves a database between versions.

Files are ``migrations/NNNN_name.up.sql`` and ``NNNN_name.down.sql``, numbered
from 1 with no gap. Applied versions are rows in ``schema_migrations``; a move
holds an advisory lock, so two engines starting at once do not both apply one.

A file is one transaction unless cut by directive lines:

- ``-- migration:split`` starts a step in a transaction of its own;
- ``-- migration:split no-transaction`` starts a step outside any transaction,
  for ``CREATE INDEX CONCURRENTLY``; it holds one statement.

The version row goes in (or out) with the last step. A split migration that
fails part way keeps its earlier steps and its old version, so every step must
be safe to run twice (``IF NOT EXISTS``, ``IF EXISTS``): an up migration is run
again on the next start, a down one when the operator moves back again.

Keep up migrations additive where possible: queries name their columns, so an
engine rolled back to an older release keeps working on a newer schema.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from importlib.resources import files
from typing import TYPE_CHECKING

from crucible.store import clock

if TYPE_CHECKING:
    import asyncpg
    from asyncpg.pool import PoolConnectionProxy

    AnyConnection = asyncpg.Connection | PoolConnectionProxy

# Any fixed number; this one is "crstore" in ASCII.
SCHEMA_LOCK = 0x63_72_73_74_6F_72_65

MIGRATION_FILE_NAME = re.compile(r"(\d{4})_([a-z0-9_]+)\.(up|down)\.sql")

MIGRATION_DIRECTIVE = re.compile(r"--\s*migration:(.*)")
SPLIT = "split"
SPLIT_NO_TRANSACTION = "split no-transaction"

VERSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
  version    INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  applied_at TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class Step:
    sql: str
    in_transaction: bool = True


def is_comment_or_blank(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("--")


def statement_count(sql: str) -> int:
    """Counted by ``;`` outside comment lines: a migration keeps ``;`` out of
    its string literals."""
    code = "\n".join(line for line in sql.splitlines() if not is_comment_or_blank(line))
    return sum(1 for statement in code.split(";") if statement.strip())


def split_steps(sql: str, file_label: str) -> tuple[Step, ...]:
    """Raises, naming ``file_label``, on an unknown directive or on a
    no-transaction step with more than one statement."""
    steps: list[Step] = []
    step_lines: list[str] = []
    in_transaction = True

    def finish_step() -> None:
        if all(is_comment_or_blank(line) for line in step_lines):
            return
        step_sql = "\n".join(step_lines).strip()
        if not in_transaction and statement_count(step_sql) > 1:
            raise ValueError(
                f"{file_label}: a step outside a transaction holds one statement — Postgres runs several sent "
                f"at once in one transaction; put -- migration:{SPLIT_NO_TRANSACTION} before each"
            )
        steps.append(Step(step_sql, in_transaction))

    for line in sql.splitlines():
        directive = MIGRATION_DIRECTIVE.fullmatch(line.strip())
        if directive is None:
            step_lines.append(line)
            continue
        directive_text = " ".join(directive[1].split())
        if directive_text not in (SPLIT, SPLIT_NO_TRANSACTION):
            raise ValueError(
                f"{file_label}: unknown directive {line.strip()!r} — known: -- migration:{SPLIT}, "
                f"-- migration:{SPLIT_NO_TRANSACTION}"
            )
        finish_step()
        step_lines, in_transaction = [], directive_text == SPLIT
    finish_step()
    return tuple(steps)


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    up_sql: str
    down_sql: str
    up_steps: tuple[Step, ...] = field(init=False, repr=False)
    down_steps: tuple[Step, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        file_label = f"migration {self.version:04d}_{self.name}"
        object.__setattr__(self, "up_steps", split_steps(self.up_sql, f"{file_label}.up.sql"))
        object.__setattr__(self, "down_steps", split_steps(self.down_sql, f"{file_label}.down.sql"))


def load_migrations() -> list[Migration]:
    """In version order. Raises on a misnamed file, a missing up or down
    half, or a gap in the numbering."""
    sql_by_version: dict[int, dict[str, str]] = {}
    name_by_version: dict[int, str] = {}
    for migration_file in (files("crucible.store.postgres") / "migrations").iterdir():
        if not migration_file.name.endswith(".sql"):
            continue
        parsed_name = MIGRATION_FILE_NAME.fullmatch(migration_file.name)
        if parsed_name is None:
            raise ValueError(
                f"migration file {migration_file.name!r} is not named NNNN_name.up.sql or NNNN_name.down.sql"
            )
        version, name, direction = int(parsed_name[1]), parsed_name[2], parsed_name[3]
        if name_by_version.setdefault(version, name) != name:
            raise ValueError(f"migration {version:04d} has two names: {name_by_version[version]!r} and {name!r}")
        sql_by_version.setdefault(version, {})[direction] = migration_file.read_text(encoding="utf-8")

    migrations = []
    for expected_version, version in enumerate(sorted(sql_by_version), 1):
        if version != expected_version:
            raise ValueError(f"migration {expected_version:04d} is missing (the next one found is {version:04d})")
        sql_by_direction = sql_by_version[version]
        if set(sql_by_direction) != {"up", "down"}:
            raise ValueError(f"migration {version:04d}_{name_by_version[version]} needs both an up and a down file")
        migrations.append(Migration(version, name_by_version[version], sql_by_direction["up"], sql_by_direction["down"]))
    return migrations


async def schema_version(connection: AnyConnection) -> int:
    """0 for a database no migration was applied to."""
    await connection.execute(VERSIONS_TABLE)
    version = await connection.fetchval("SELECT MAX(version) FROM schema_migrations")
    return int(version or 0)


async def migrate(
    connection: AnyConnection, migrations: list[Migration], *, to: int | None = None
) -> tuple[int, int]:
    """Move to version ``to`` (the newest when None); returns (version before,
    version after). With ``to`` None, a database newer than this engine is left
    as it is: an older engine does not undo what a newer one applied."""
    newest_version = len(migrations)
    if to is not None and not 0 <= to <= newest_version:
        raise ValueError(f"no schema version {to}: this engine knows 0 to {newest_version}")
    await connection.execute("SELECT pg_advisory_lock($1)", SCHEMA_LOCK)
    try:
        version_before = await schema_version(connection)
        target_version = newest_version if to is None else to
        if version_before > newest_version:
            if to is None:
                return version_before, version_before
            raise ValueError(
                f"the database is at schema version {version_before}, newer than this engine knows "
                f"({newest_version}): move it back with the engine that applied it"
            )
        for migration in migrations[version_before:target_version]:
            await run_steps(
                connection, migration.up_steps,
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES ($1, $2, $3)",
                migration.version, migration.name, clock.now_iso(),
            )
        for migration in reversed(migrations[target_version:version_before]):
            await run_steps(
                connection, migration.down_steps,
                "DELETE FROM schema_migrations WHERE version = $1", migration.version,
            )
        return version_before, await schema_version(connection)
    finally:
        await connection.execute("SELECT pg_advisory_unlock($1)", SCHEMA_LOCK)


async def run_steps(
    connection: AnyConnection, steps: tuple[Step, ...], version_row_sql: str, *version_row_params: object
) -> None:
    """The version row is written with the last step: in its transaction, or
    right after it when it runs outside one."""
    *leading_steps, last_step = steps or (Step(""),)
    for step in leading_steps:
        if step.in_transaction:
            async with connection.transaction():
                await connection.execute(step.sql)
        else:
            await connection.execute(step.sql)
    if last_step.in_transaction:
        async with connection.transaction():
            if last_step.sql:
                await connection.execute(last_step.sql)
            await connection.execute(version_row_sql, *version_row_params)
    else:
        await connection.execute(last_step.sql)
        await connection.execute(version_row_sql, *version_row_params)
