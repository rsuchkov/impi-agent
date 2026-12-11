"""What is particular to the PostgreSQL backend (crucible/store/postgres/),
beside the conformance suite it passes with the others: how a record lies in
its table, the migrations, and the migrator that moves a database between them.

Most of these need no server. The ones that take the `backend` fixture do, and
are gated like that suite: they run under `make test-postgres`.
"""

import asyncio
import dataclasses
import json
import logging
import os
import re
import uuid

import pytest

from crucible.ports.chat.types import KIND_DM
from crucible.ports.traces import TraceRecord
from crucible.store.base import VersionedSchema
from tests.conftest import POSTGRES_URL_ENV, PostgresBackend

asyncpg = pytest.importorskip("asyncpg")

pytestmark = pytest.mark.store


@pytest.fixture
def backend():
    if not os.environ.get(POSTGRES_URL_ENV):
        pytest.skip("needs a Postgres server")
    opened = PostgresBackend(os.environ[POSTGRES_URL_ENV], f"crucible_test_{uuid.uuid4().hex}")
    try:
        yield opened
    finally:
        opened.cleanup()


async def test_two_engines_opening_one_empty_database_at_once_both_start(backend: PostgresBackend) -> None:
    """Each builds the schema on its first call; the advisory lock makes the
    second wait for the first rather than fail on a table half made."""
    stores = [backend.open() for _ in range(4)]
    try:
        made = await asyncio.gather(
            *(store.get_or_create("assistant", f"dm{i}", f"dm{i}", KIND_DM) for i, store in enumerate(stores))
        )
        assert all(created for _, created in made)
        assert len(await stores[0].list()) == 4
    finally:
        await asyncio.gather(*(store.close() for store in stores))


async def test_a_second_start_on_a_made_schema_changes_nothing(backend: PostgresBackend) -> None:
    first = backend.open()
    try:
        await first.get_or_create("assistant", "dm1", "dm1", KIND_DM)
    finally:
        await first.close()
    again = backend.open()
    try:
        assert [r.conversation_id for r in await again.list()] == ["dm1"]
    finally:
        await again.close()


async def _tables(backend: PostgresBackend) -> set[str]:
    conn = await asyncpg.connect(os.environ[POSTGRES_URL_ENV], database=backend._database)
    try:
        rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        return {row["tablename"] for row in rows}
    finally:
        await conn.close()


async def test_the_schema_moves_back_to_nothing_and_forward_again(backend: PostgresBackend) -> None:
    from crucible.store.postgres.schema_versions import load_migrations

    newest = len(load_migrations())
    store = backend.open()
    assert isinstance(store, VersionedSchema)
    try:
        assert await store.migrate_schema() == (0, newest)
        assert {"sessions", "tasks", "schema_migrations"} <= await _tables(backend)
        assert await store.migrate_schema(0) == (newest, 0)
        assert await _tables(backend) == {"schema_migrations"}
        assert await store.migrate_schema() == (0, newest)
        assert await store.migrate_schema() == (newest, newest)  # nothing left to do
    finally:
        await store.close()


async def test_the_schema_moves_one_version_at_a_time_from_scratch(backend: PostgresBackend) -> None:
    """Each migration takes the database one version on, or back, and only by
    its own tables: what an update that ships one migration does."""
    from crucible.store.postgres.schema_versions import load_migrations

    assert len(load_migrations()) >= 2
    store = backend.open()
    assert isinstance(store, VersionedSchema)
    try:
        assert await store.migrate_schema(1) == (0, 1)
        first = await _tables(backend)
        assert "sessions" in first and "connections" not in first
        assert await store.migrate_schema(2) == (1, 2)
        assert {"connections", "mcp_grants"} <= await _tables(backend)
        assert await store.migrate_schema(1) == (2, 1)
        assert await _tables(backend) == first
        assert await store.migrate_schema(0) == (1, 0)
        assert await _tables(backend) == {"schema_migrations"}
    finally:
        await store.close()
    # And an engine's first call from nothing brings it all the way.
    fresh = backend.open()
    try:
        await fresh.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        assert await fresh.get_connection("alice", "github") is None  # a 0002 table answers
    finally:
        await fresh.close()


async def test_a_version_this_engine_does_not_know_is_run_on_and_not_undone(
    backend: PostgresBackend, caplog: pytest.LogCaptureFixture
) -> None:
    """What an engine rolled back by an update meets: the newer one's schema.
    It runs on it (migrations only add) and refuses to move it back blind."""
    first = backend.open()
    try:
        await first.list()  # brings the schema to the newest
        pool = await first._connected()  # type: ignore[attr-defined]
        await pool.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (999, 'from_the_future', '')"
        )
    finally:
        await first.close()

    older = backend.open()
    assert isinstance(older, VersionedSchema)
    try:
        with caplog.at_level(logging.WARNING):
            assert await older.list() == []
        assert "newer than this engine knows" in caplog.text
        with pytest.raises(ValueError, match="move it back with the engine that applied it"):
            await older.migrate_schema(0)
    finally:
        await older.close()


async def _connect(backend: PostgresBackend):
    return await asyncpg.connect(os.environ[POSTGRES_URL_ENV], database=backend._database)


async def test_a_step_outside_a_transaction_builds_an_index_concurrently_and_back(backend: PostgresBackend) -> None:
    from crucible.store.postgres.schema_versions import (
        Migration,
        load_migrations,
        migrate,
        schema_version,
    )

    shipped = load_migrations()
    extra = Migration.parse(
        len(shipped) + 1, "notes",
        "CREATE TABLE IF NOT EXISTS notes (agent TEXT NOT NULL);\n"
        "-- migration:split no-transaction\n"
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS notes_agent ON notes (agent);\n",
        "-- migration:split no-transaction\n"
        "DROP INDEX CONCURRENTLY IF EXISTS notes_agent;\n"
        "-- migration:split\n"
        "DROP TABLE IF EXISTS notes;\n",
    )
    conn = await _connect(backend)
    try:
        assert await migrate(conn, [*shipped, extra]) == (0, extra.version)
        assert await conn.fetchval("SELECT to_regclass('notes_agent') IS NOT NULL")
        assert await migrate(conn, [*shipped, extra], to=len(shipped)) == (extra.version, len(shipped))
        assert await conn.fetchval("SELECT to_regclass('notes') IS NULL")
        assert await schema_version(conn) == len(shipped)
    finally:
        await conn.close()


async def test_a_split_migration_that_fails_part_way_keeps_its_earlier_steps_and_runs_again(
    backend: PostgresBackend,
) -> None:
    from crucible.store.postgres.schema_versions import (
        Migration,
        load_migrations,
        migrate,
        schema_version,
    )

    shipped = load_migrations()
    version = len(shipped) + 1
    broken = Migration.parse(
        version, "notes",
        "CREATE TABLE IF NOT EXISTS notes (agent TEXT NOT NULL);\n-- migration:split\nCREATE TABLE nope (;\n", "",
    )
    mended = Migration.parse(
        version, "notes",
        "CREATE TABLE IF NOT EXISTS notes (agent TEXT NOT NULL);\n-- migration:split\n"
        "CREATE TABLE IF NOT EXISTS more_notes (agent TEXT NOT NULL);\n",
        "DROP TABLE IF EXISTS more_notes;\nDROP TABLE IF EXISTS notes;\n",
    )
    conn = await _connect(backend)
    try:
        with pytest.raises(asyncpg.PostgresSyntaxError):
            await migrate(conn, [*shipped, broken])
        assert await schema_version(conn) == len(shipped)  # the version row goes with the last step
        assert await conn.fetchval("SELECT to_regclass('notes') IS NOT NULL")  # the first step stays
        assert await migrate(conn, [*shipped, mended]) == (len(shipped), version)
        assert await conn.fetchval("SELECT to_regclass('more_notes') IS NOT NULL")
    finally:
        await conn.close()


# -- how a record lies in its table, and the migration files (no server) ---------

TRACE = TraceRecord(token="t1", agent="assistant", conversation_id="c1", created_at="a", finished_at="b", calls="[]")


def test_a_record_table_keeps_the_rest_in_its_body_and_skips_what_it_does_not_know() -> None:
    from crucible.store.postgres.base import RecordTable

    table = RecordTable.of(TraceRecord, "tool_traces", columns=("token", "finished_at"), body="body")
    assert table.insert() == 'INSERT INTO "tool_traces" ("token", "finished_at", "body") VALUES ($1, $2, $3::jsonb)'

    token, finished_at, body = table.values(TRACE)
    kept = json.loads(body) | {"added_by_a_newer_engine": 1}

    assert table.from_row({"token": token, "finished_at": finished_at, "body": json.dumps(kept)}) == TRACE


@pytest.mark.parametrize(
    ("name", "columns", "body", "refusal"),
    [
        ('tool_traces"; DROP TABLE sessions; --', (), "", "not a plain SQL name"),
        ("Tool_Traces", (), "", "not a plain SQL name"),
        ("t" * 64, (), "", "not a plain SQL name"),
        ("tool_traces", ("token",), "body; --", "not a plain SQL name"),
        ("tool_traces", ("token",), "", "only when the rest goes in a body column"),
        ("tool_traces", ("tokn",), "body", "tokn is not a field of TraceRecord"),
        ("tool_traces", ("token", "token"), "body", "named twice"),
        ("tool_traces", ("token",), "calls", "also a field"),
    ],
)
def test_a_record_table_refuses_what_could_change_its_sql(
    name: str, columns: tuple[str, ...], body: str, refusal: str
) -> None:
    from crucible.store.postgres.base import RecordTable

    with pytest.raises(ValueError, match=refusal):
        RecordTable.of(TraceRecord, name, columns=columns, body=body)


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        ('["not", "an", "object"]', "body column holds list, not an object"),
        ('{"agent": 7}', "agent in the body column is int, not str"),
    ],
)
def test_a_record_table_refuses_a_body_it_did_not_write(body: str, refusal: str) -> None:
    from crucible.store.postgres.base import RecordTable

    table = RecordTable.of(TraceRecord, "tool_traces", columns=("token", "finished_at"), body="body")
    with pytest.raises(ValueError, match=refusal):
        table.from_row({"token": "t1", "finished_at": "b", "body": body})


@pytest.mark.parametrize("changed", [{"token": "t\x00"}, {"agent": "assis\x00tant"}], ids=["column", "body"])
def test_a_record_table_refuses_a_nul_postgres_cannot_store_and_names_where(changed: dict[str, str]) -> None:
    from crucible.store.postgres.base import RecordTable

    table = RecordTable.of(TraceRecord, "tool_traces", columns=("token", "finished_at"), body="body")
    with pytest.raises(ValueError, match=rf"^tool_traces: {next(iter(changed))} holds a NUL character"):
        table.values(dataclasses.replace(TRACE, **changed))


def test_a_record_table_cannot_be_changed_once_made() -> None:
    from crucible.store.postgres.base import RecordTable

    table = RecordTable.of(TraceRecord, "tool_traces", columns=("token",), body="body")
    with pytest.raises(dataclasses.FrozenInstanceError):
        table.table_name = "sessions"  # type: ignore[misc]


def test_a_column_list_names_every_stored_column_or_the_ones_asked() -> None:
    from crucible.store.postgres.base import RecordTable

    table = RecordTable.of(TraceRecord, "tool_traces", columns=("token", "finished_at"), body="body")
    assert table.column_list() == '"token", "finished_at", "body"'
    assert table.column_list("token") == '"token"'
    with pytest.raises(ValueError, match=r"^tool_traces: owner is not a column$"):
        table.column_list("token", "owner")


def test_no_two_postgres_facets_name_a_constant_alike() -> None:
    """The facets' SQL constants live on their mixins, and the mixins merge into
    one class: two of one name would leave one facet running the other's SQL."""
    from crucible.store.postgres import PostgresSessionStore

    owners: dict[str, str] = {}
    for cls in PostgresSessionStore.__mro__:
        for name in vars(cls):
            if name.isupper():
                assert name not in owners, f"{name} is on both {owners[name]} and {cls.__name__}"
                owners[name] = cls.__name__


def test_the_migrations_are_numbered_paired_and_undo_what_they_make() -> None:
    """Checked offline, so a misnamed file or a forgotten down half fails here
    and not on a deployment's first start."""
    from crucible.store.postgres.schema_versions import load_migrations

    migrations = load_migrations()
    assert [migration.version for migration in migrations] == list(range(1, len(migrations) + 1))
    tables_of_earlier_migrations: set[str] = set()
    for migration in migrations:
        label = f"{migration.version:04d}_{migration.name}"
        up_sql = "\n".join(step.sql for step in migration.up_steps)
        down_sql = "\n".join(step.sql for step in migration.down_steps)
        tables_created = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", up_sql))
        tables_dropped = set(re.findall(r"DROP TABLE IF EXISTS (\w+)", down_sql))
        assert tables_created == tables_dropped, f"{label}: its down file does not undo its up file"
        assert not tables_created & tables_of_earlier_migrations, f"{label} makes a table an earlier migration made"
        for step in migration.up_steps:  # one table per step: a failed step keeps the tables made before it
            assert step.sql.count("CREATE TABLE") <= 1, f"{label}: two tables in one step"
        tables_of_earlier_migrations |= tables_created
    assert {"sessions", "connections"} <= tables_of_earlier_migrations


def test_a_migration_file_is_cut_into_steps_at_its_split_lines() -> None:
    from crucible.store.postgres.schema_versions import Step, split_steps

    sql = """-- What this migration is for.
CREATE TABLE a (x TEXT);
-- migration:split
CREATE TABLE b (x TEXT);
--migration:split   no-transaction
CREATE INDEX CONCURRENTLY IF NOT EXISTS b_x ON b (x);
-- migration:split
-- only a comment: left out
"""
    assert split_steps(sql, "0002_x.up.sql") == (
        Step("-- What this migration is for.\nCREATE TABLE a (x TEXT);"),
        Step("CREATE TABLE b (x TEXT);"),
        Step("CREATE INDEX CONCURRENTLY IF NOT EXISTS b_x ON b (x);", in_transaction=False),
    )
    assert split_steps("CREATE TABLE a (x TEXT);", "0002_x.up.sql") == (Step("CREATE TABLE a (x TEXT);"),)


@pytest.mark.parametrize(
    ("sql", "refusal"),
    [
        ("SELECT 1;\n-- migration:splitt\nSELECT 2;", "unknown directive '-- migration:splitt'"),
        (
            "-- migration:split no-transaction\n"
            "CREATE INDEX CONCURRENTLY a_x ON a (x);\nCREATE INDEX CONCURRENTLY a_y ON a (y);",
            "a step outside a transaction holds one statement",
        ),
    ],
    ids=["unknown-directive", "two-statements-outside-a-transaction"],
)
def test_a_migration_file_the_migrator_cannot_run_as_written_is_refused_with_its_name(sql: str, refusal: str) -> None:
    from crucible.store.postgres.schema_versions import Migration

    with pytest.raises(ValueError, match=rf"^migration 0002_x\.up\.sql: {refusal}"):
        Migration.parse(2, "x", sql, "")
