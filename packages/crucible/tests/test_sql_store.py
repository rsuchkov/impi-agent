# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What is true of the relational store's mechanism rather than of its port.

The behaviour every backend owes lives in test_session_store.py and its
siblings; this file is for the database itself — the files of earlier versions
it adopts, the pragmas it sets on SQLite, the columns an older engine would
still read after a rollback, and the revisions that bring a database to the
tables the facets query. These assertions reach past the port on purpose
(``run_sql``): they are about the mechanism, not about what the store promises.
"""

import asyncio
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect, text
from sqlalchemy.exc import IntegrityError

from crucible.ports.agent.session_notes import SessionNote
from crucible.ports.chat.directory import AgentInfo
from crucible.store.base import FormRecord, InteractionRecord, SchedulerHeartbeat
from crucible.store.sql import SqlStore, dialect, migrate, sqlite_url
from crucible.store.sql.migrate import VERSION_TABLE, back_up_legacy_sqlite
from crucible.store.sql.schema import metadata
from crucible.testing.sql import legacy_sqlite, run_sql
from tests.conftest import BACKENDS, backend_for
from tests.test_approval_store import _audit, _grant
from tests.test_scheduler_store import T0, T1, T2, _run, _task


async def test_migration_adds_last_user_id_to_old_db(tmp_path: Path) -> None:
    # Simulate a pre-ephemeral DB: sessions table WITHOUT last_user_id.
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY, agent TEXT NOT NULL, "
        "channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "runtime_session_id TEXT NOT NULL, created_at TEXT NOT NULL, last_active TEXT NOT NULL, "
        "UNIQUE (agent, conversation_id));"
        "INSERT INTO sessions (agent, channel_id, conversation_id, kind, runtime_session_id, "
        "created_at, last_active) VALUES "
        "('assistant','ch1','root1','thread','assistant--root1','2020-01-01','2020-01-01');"
    )
    conn.commit()
    conn.close()

    store = SqlStore(sqlite_url(db))  # opening runs the migration
    try:
        rec = await store.get_by_runtime_session("assistant--root1")
        assert rec is not None and rec.last_user_id == ""  # backfilled default
        # And the column is writable now.
        await store.touch("assistant", "root1", user_id="u9")
        rec2 = await store.get_by_runtime_session("assistant--root1")
        assert rec2 is not None and rec2.last_user_id == "u9"
    finally:
        await store.close()


async def test_migration_adds_post_id_to_old_pending_forms(tmp_path: Path) -> None:
    # Simulate a DB from before the form button could be retired: pending_forms
    # WITHOUT post_id, holding a form that was already waiting for a click.
    db = tmp_path / "old-forms.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE pending_forms (token TEXT PRIMARY KEY, agent TEXT NOT NULL, "
        "channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "spec TEXT NOT NULL, created_at TEXT NOT NULL);"
        "INSERT INTO pending_forms VALUES ('t-old','assistant','ch1','root1','thread',"
        "'{}','2020-01-01');"
    )
    conn.commit()
    conn.close()

    store = SqlStore(sqlite_url(db))  # opening runs the migration
    try:
        old = await store.get_form("t-old")
        assert old is not None and old.post_id == ""  # nothing to retire: no id was recorded
        await store.create_form(
            FormRecord(token="t-new", agent="assistant", channel_id="ch1",
                       conversation_id="root1", kind="thread", spec="{}",
                       created_at="2026-01-01", post_id="p-42")
        )
        fresh = await store.get_form("t-new")
        assert fresh is not None and fresh.post_id == "p-42"  # and the column is writable
    finally:
        await store.close()


async def test_an_older_engine_still_reads_a_migrated_db(tmp_path: Path) -> None:
    """`impi update` offers a rollback, so yesterday's engine must survive today's
    schema. It queries by explicit column lists, so an added column is invisible
    to it — this pins that."""
    db = tmp_path / "new.sqlite"
    store = SqlStore(sqlite_url(db))  # current schema
    await store.create_form(
        FormRecord(token="t1", agent="assistant", channel_id="ch1", conversation_id="root1",
                   kind="thread", spec="{}", created_at="2026-01-01", post_id="p1")
    )
    await store.get_or_create("assistant", "ch1", "root1", "thread", user_id="u1")
    await store.close()

    old_form_cols = "token, agent, channel_id, conversation_id, kind, spec, created_at"
    old_session_cols = ("agent, channel_id, conversation_id, kind, runtime_session_id, "
                        "created_at, last_active")
    conn = sqlite3.connect(str(db))
    try:
        assert len(conn.execute(f"SELECT {old_form_cols} FROM pending_forms").fetchone()) == 7
        assert len(conn.execute(f"SELECT {old_session_cols} FROM sessions").fetchone()) == 7
        # Writing the old way works too: the added columns carry defaults.
        conn.execute(
            f"INSERT INTO pending_forms ({old_form_cols}) VALUES (?,?,?,?,?,?,?)",
            ("t2", "assistant", "ch1", "root1", "thread", "{}", "2026-01-01"),
        )
        conn.commit()
    finally:
        conn.close()


async def test_a_busy_timeout_is_set_so_the_second_process_waits(tmp_path: Path) -> None:
    # The CLI runs in its own container against the same file; without a timeout
    # a write that lands during the engine's write fails instead of waiting.
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        assert await run_sql(store, "PRAGMA busy_timeout") == [(5000,)]
    finally:
        await store.close()


async def test_a_lost_claim_leaves_no_transaction_open(tmp_path: Path) -> None:
    # A no-match UPDATE still opens a transaction; without a rollback the write
    # lock would be held until something else committed. The conformance suite
    # pins that the loser writes nothing; this pins that another process can
    # write at once after it, without waiting on a lock.
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        await store.create_task(_task())

        lost = await store.claim_due(
            task_id="tsk_1", seen_due_at="2026-01-01T00:00:00+00:00",  # stale token
            next_run_at=T1, due_at=T1, run=_run(), owner="sched-a",
            lease_until=T2, now=T0,
        )

        assert lost is None
        with closing(sqlite3.connect(tmp_path / "db.sqlite", timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")  # the write lock, at once or never
            other.rollback()
    finally:
        await store.close()


async def test_the_heartbeat_really_is_one_row(tmp_path: Path) -> None:
    # The port only promises that reading gives the latest beat. In SQLite that
    # is a single overwritten row, and an appending bug would still read right
    # while the table grew for as long as the engine ran.
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        beat = SchedulerHeartbeat(
            scheduler_id="sched-a", pid=42, version="0.7.1", started_at=T0,
            last_tick_at=T0, tick_seq=1, interval_s=20.0, next_wake_at=T1,
            next_task_id="tsk_1", next_task_name="digest", running_count=0,
            tasks_total=1, last_error="", last_error_at="",
        )
        await store.write_heartbeat(beat)
        await store.write_heartbeat(
            SchedulerHeartbeat(**{**beat.__dict__, "tick_seq": 2, "last_tick_at": T1})
        )

        assert await run_sql(store, "SELECT count(*) FROM scheduler_heartbeat") == [(1,)]
    finally:
        await store.close()


async def test_no_table_can_hold_a_secret_value(tmp_path: Path) -> None:
    """The whole point of the split: whatever a caller was handed, the DB file
    must not contain it."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        await store.create_grant(_grant())
        await store.record_decision(_audit())
        await _assert_no_secret_columns(store)
    finally:
        await store.close()


async def _assert_no_secret_columns(store: SqlStore) -> None:
    tables = [
        row[0]
        for row in await run_sql(store, "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'approval_%'")
    ]
    assert set(tables) == {"approval_grants", "approval_audit"}
    columns: set[str] = set()
    for table in tables:
        columns |= {row[1] for row in await run_sql(store, f"PRAGMA table_info({table})")}
    assert not columns & {"value", "secret_value", "ciphertext", "token"}


async def test_two_rows_cannot_share_one_runtime_key(tmp_path: Path) -> None:
    # The derivation keeps runtime keys apart; the index is what notices if it
    # ever stops doing so — on an old file as well as a new one.
    store = SqlStore(sqlite_url(tmp_path / "s.db"))
    try:
        await store.get_or_create("assistant", "ch1", "a", "dm")
        with pytest.raises(IntegrityError):
            await run_sql(
                store,
                "INSERT INTO sessions (agent, channel_id, conversation_id, kind, "
                "runtime_session_id, created_at, last_active) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("assistant", "ch1", "b", "dm", "assistant--a", "t", "t"),
            )
    finally:
        await store.close()


async def test_migration_dates_the_answered_messages_of_an_old_db(tmp_path: Path) -> None:
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE processed_posts (agent TEXT NOT NULL, post_id TEXT NOT NULL, "
        "PRIMARY KEY (agent, post_id));"
        "INSERT INTO processed_posts VALUES ('assistant', 'ancient');"
    )
    conn.commit()
    conn.close()

    store = SqlStore(sqlite_url(db))
    try:
        # The undated row counts as older than anything: the first prune takes it.
        assert await store.prune_processed(before="2000-01-01T00:00:00+00:00") == 1
        assert await store.mark_processed("assistant", "ancient") is True
        cols = {row[1] for row in await run_sql(store, "PRAGMA table_info(processed_posts)")}
        assert "seen_at" in cols
    finally:
        await store.close()


async def test_an_old_file_with_two_conversations_on_one_runtime_key_is_refused_by_name(
    tmp_path: Path,
) -> None:
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY, agent TEXT NOT NULL, "
        "channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "runtime_session_id TEXT NOT NULL, created_at TEXT NOT NULL, last_active TEXT NOT NULL, "
        "last_user_id TEXT NOT NULL DEFAULT '', UNIQUE (agent, conversation_id));"
        "INSERT INTO sessions (agent, channel_id, conversation_id, kind, runtime_session_id, "
        "created_at, last_active) VALUES "
        "('assistant','ch','john@x','dm','assistant--john-x','t','t'),"
        "('assistant','ch','john-x','dm','assistant--john-x','t','t');"
    )
    conn.commit()
    conn.close()
    store = SqlStore(sqlite_url(db))
    try:
        with pytest.raises(RuntimeError, match="assistant/john@x.*sessions_cli --db <this file> delete"):
            await store.get_by_runtime_session("assistant--john-x")
    finally:
        await store.close()


async def test_migration_adds_last_engine_turn_at_to_old_db(tmp_path: Path) -> None:
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY, agent TEXT NOT NULL, "
        "channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "runtime_session_id TEXT NOT NULL, created_at TEXT NOT NULL, last_active TEXT NOT NULL, "
        "last_user_id TEXT NOT NULL DEFAULT '', UNIQUE (agent, conversation_id));"
        "INSERT INTO sessions (agent, channel_id, conversation_id, kind, runtime_session_id, "
        "created_at, last_active) VALUES "
        "('assistant','ch1','root1','thread','assistant--root1','2020-01-01','2020-01-01');"
    )
    conn.commit()
    conn.close()

    store = SqlStore(sqlite_url(db))
    try:
        rec = await store.get_by_runtime_session("assistant--root1")
        assert rec is not None and rec.last_engine_turn_at == ""
        await store.touch("assistant", "root1", engine_turn=True)
        rec2 = await store.get_by_runtime_session("assistant--root1")
        assert rec2 is not None and rec2.last_engine_turn_at != ""
    finally:
        await store.close()


async def test_migration_adds_the_watch_columns_to_an_old_tasks_table(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from crucible.scheduler.admin import TaskAdmin

    db = tmp_path / "old.sqlite"
    legacy_sqlite(  # v0.65.0's file, minus the columns: adopting it adds them back
        db, "ALTER TABLE tasks DROP COLUMN watch_key", "ALTER TABLE tasks DROP COLUMN expires_at",
    )

    store = SqlStore(sqlite_url(db))
    try:
        record, _ = await store.get_or_create("assistant", "ch1", "dm1", "dm", user_id="u1")
        admin = TaskAdmin(store, store, default_timezone="UTC")
        view = await admin.watch(
            "assistant", record.runtime_session_id, name="w", watch_key="k", every_s=30,
            until=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        found = await store.get_task(view.id)
        assert found is not None and found.watch_key == "k" and found.expires_at
    finally:
        await store.close()


async def test_migration_adds_cut_short_to_old_db(tmp_path: Path) -> None:
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY, agent TEXT NOT NULL, "
        "channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "runtime_session_id TEXT NOT NULL, created_at TEXT NOT NULL, last_active TEXT NOT NULL, "
        "last_user_id TEXT NOT NULL DEFAULT '', last_engine_turn_at TEXT NOT NULL DEFAULT '', "
        "UNIQUE (agent, conversation_id));"
        "INSERT INTO sessions (agent, channel_id, conversation_id, kind, runtime_session_id, "
        "created_at, last_active) VALUES "
        "('assistant','ch1','root1','thread','assistant--root1','2020-01-01','2020-01-01');"
    )
    conn.commit()
    conn.close()

    store = SqlStore(sqlite_url(db))
    try:
        rec = await store.get_by_runtime_session("assistant--root1")
        assert rec is not None and rec.cut_short == ""
        await store.set_cut_short("assistant", "root1", "stopped")
        noted = await store.get_by_runtime_session("assistant--root1")
        assert noted is not None and noted.cut_short == "stopped"
    finally:
        await store.close()


async def test_migration_adds_the_gateway_columns_to_old_db(tmp_path: Path) -> None:
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY, agent TEXT NOT NULL, "
        "channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "runtime_session_id TEXT NOT NULL, created_at TEXT NOT NULL, last_active TEXT NOT NULL, "
        "last_user_id TEXT NOT NULL DEFAULT '', last_engine_turn_at TEXT NOT NULL DEFAULT '', "
        "cut_short TEXT NOT NULL DEFAULT '', UNIQUE (agent, conversation_id));"
        "CREATE TABLE pending_interactions (interaction_id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, "
        "agent TEXT NOT NULL, channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "created_at TEXT NOT NULL);"
        "INSERT INTO sessions (agent, channel_id, conversation_id, kind, runtime_session_id, "
        "created_at, last_active) VALUES "
        "('assistant','ch1','root1','thread','assistant--root1','2020-01-01','2020-01-01');"
        "INSERT INTO pending_interactions VALUES ('i1', 't1', 'assistant', 'ch1', 'root1', 'thread', '2020-01-01');"
    )
    conn.commit()
    conn.close()

    store = SqlStore(sqlite_url(db))
    try:
        rec = await store.get_by_runtime_session("assistant--root1")
        assert rec is not None and rec.gateways == "" and rec.last_gateway == ""
        from crucible.store.base import GatewayAddress

        await store.set_gateway_address("assistant", "root1", "mattermost", GatewayAddress("ch1", "root1", "thread"))
        await store.get_or_create("assistant", "ch1", "root1", "thread", gateway="mattermost")
        moved = await store.get_by_runtime_session("assistant--root1")
        assert moved is not None and moved.last_gateway == "mattermost" and "mattermost" in moved.gateways
        taken = await store.take_interaction("t1")
        assert taken is not None and taken.gateway == ""
    finally:
        await store.close()


async def test_migration_adds_the_thread_to_old_widgets_and_forms(tmp_path: Path) -> None:
    # A DB from before a widget could say "the direct message, answered in this
    # thread": both pending tables without thread_root_id, each holding a row.
    db = tmp_path / "old-widgets.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE pending_interactions (interaction_id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, "
        "agent TEXT NOT NULL, channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL, kind TEXT NOT NULL, "
        "created_at TEXT NOT NULL, gateway TEXT NOT NULL DEFAULT '');"
        "INSERT INTO pending_interactions VALUES ('i-old','t-old','assistant','dm1','dm1','dm','2020-01-01','slack');"
        "CREATE TABLE pending_forms (token TEXT PRIMARY KEY, agent TEXT NOT NULL, channel_id TEXT NOT NULL, "
        "conversation_id TEXT NOT NULL, kind TEXT NOT NULL, spec TEXT NOT NULL, created_at TEXT NOT NULL, "
        "post_id TEXT NOT NULL DEFAULT '', handler TEXT NOT NULL DEFAULT '', gateway TEXT NOT NULL DEFAULT '');"
        "INSERT INTO pending_forms VALUES ('f-old','assistant','dm1','dm1','dm','{}','2020-01-01','p1','','slack');"
    )
    conn.commit()
    conn.close()

    store = SqlStore(sqlite_url(db))  # opening runs the migration
    try:
        old = await store.take_interaction("t-old")
        assert old is not None and old.thread_root_id == "" and old.gateway == "slack"  # at the address, as before
        form = await store.get_form("f-old")
        assert form is not None and form.thread_root_id == ""
        await store.create_interaction(InteractionRecord(
            interaction_id="i-new", token="t-new", agent="assistant", channel_id="dm1", conversation_id="dm1",
            kind="dm", created_at="2026-01-01", gateway="slack", thread_root_id="1700.1",
        ))
        fresh = await store.take_interaction("t-new")
        assert fresh is not None and fresh.thread_root_id == "1700.1"  # and the column is writable
        await store.create_form(FormRecord(
            token="f-new", agent="assistant", channel_id="dm1", conversation_id="dm1", kind="dm", spec="{}",
            created_at="2026-01-01", post_id="p2", gateway="slack", thread_root_id="1700.1",
        ))
        kept = await store.get_form("f-new")
        assert kept is not None and kept.thread_root_id == "1700.1"
    finally:
        await store.close()


SQL_BACKENDS = [name for name in BACKENDS if name != "mongo"]


@pytest.mark.parametrize("backend_name", SQL_BACKENDS)
async def test_the_newest_revision_makes_the_tables_the_facets_query(backend_name: str, tmp_path: Path) -> None:
    """The baseline is frozen apart from the live ``MetaData``; nothing but this
    keeps the two saying the same thing. A column, index or default a facet
    declares and no revision makes (or the reverse) fails here, on every
    database the environment reaches."""
    backend = backend_for(backend_name, tmp_path)
    store = backend.open()
    assert isinstance(store, SqlStore)
    try:
        await store.get_by_runtime_session("x")  # the first use brings the database up to date
        async with store._begin() as connection:  # noqa: SLF001 - the mechanism is the point
            differences = await connection.run_sync(lambda sync: compare_metadata(_context(sync, backend_name), metadata))
        assert differences == []
    finally:
        await store.close()
        backend.cleanup()


def _context(connection: Connection, backend_name: str) -> MigrationContext:
    return MigrationContext.configure(
        connection,
        opts={
            # MySQL reflects an expression default in its own spelling, which
            # Alembic cannot compare; the other two say the defaults agree, and
            # they are written once for all three.
            "compare_server_default": backend_name != "mysql",
            "include_name": lambda name, kind, parent: name != VERSION_TABLE,
        },
    )


async def test_a_file_the_previous_version_made_is_adopted_whole_with_a_copy_beside_it(tmp_path: Path) -> None:
    """Upgrading a deployment: its file has every table and no schema version.
    The rows survive in the new shapes, a copy of the file is left beside it
    first, and the file is never adopted twice."""
    db = tmp_path / "impi.db"
    legacy_sqlite(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(
            "INSERT INTO sessions (agent, channel_id, conversation_id, kind, runtime_session_id, created_at, "
            "last_active, last_user_id) VALUES ('assistant','ch1','root1','thread','assistant--root1',"
            "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00','u1');"
            "INSERT INTO approval_audit (id, at, kind, principal, scope, reason, detail, decision, approver, "
            "grant_id, request_id) VALUES ('a1','2026-01-01T00:00:00+00:00','tool','p','s','r','d','approved',"
            "'x','','');"
            "INSERT INTO approval_audit (id, at, kind, principal, scope, reason, detail, decision, approver, "
            "grant_id, request_id) VALUES ('a2','2026-01-01T00:00:00+00:00','tool','p','s','r','d','denied',"
            "'x','','');"
            "INSERT INTO processed_posts (agent, post_id, seen_at) VALUES ('assistant','p1','2026-01-01');"
        )
        conn.commit()

    store = SqlStore(sqlite_url(db))
    try:
        record = await store.get_by_runtime_session("assistant--root1")
        assert record is not None and record.last_user_id == "u1"
        assert await store.mark_processed("assistant", "p1") is False  # still answered
        seqs = await run_sql(store, "SELECT seq, id FROM approval_audit ORDER BY seq")
        assert [row[1] for row in seqs] == ["a1", "a2"]  # in the order the file held them
        assert await run_sql(store, "SELECT name FROM sqlite_master WHERE name LIKE '_legacy_%'") == []
    finally:
        await store.close()
    copies = sorted(tmp_path.glob("impi.db.before-sql-*.bak"))
    assert len(copies) == 1 and copies[0].stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(copies[0])) as copy:
        assert copy.execute("SELECT runtime_session_id FROM sessions").fetchall() == [("assistant--root1",)]

    store = SqlStore(sqlite_url(db))
    try:
        assert await store.get_by_runtime_session("assistant--root1") is not None
    finally:
        await store.close()
    assert len(sorted(tmp_path.glob("impi.db.before-sql-*.bak"))) == 1  # adopted once
    assert back_up_legacy_sqlite(db) is None  # a versioned file is nobody's legacy


async def test_a_new_file_gets_no_copy(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "impi.db"))
    try:
        await store.get_by_runtime_session("x")
    finally:
        await store.close()
    assert list(tmp_path.glob("*.bak")) == []


@pytest.mark.parametrize("backend_name", [name for name in SQL_BACKENDS if name != "sqlite"])
async def test_a_server_database_holding_the_tables_without_a_version_is_refused(
    backend_name: str, tmp_path: Path
) -> None:
    """Only a SQLite file of an earlier engine is adopted. A server database
    that already has these tables came from somewhere else (another
    application, a hand-made schema); the store will not guess at it."""
    backend = backend_for(backend_name, tmp_path)
    store = backend.open()
    assert isinstance(store, SqlStore)
    try:
        async with store._engine.begin() as connection:  # noqa: SLF001 - before the store's own first use
            await connection.exec_driver_sql("CREATE TABLE sessions (id INTEGER PRIMARY KEY)")
        with pytest.raises(RuntimeError, match="no schema version"):
            await store.get_by_runtime_session("x")
    finally:
        await store.close()
        backend.cleanup()


@pytest.mark.parametrize(
    ("url", "says"),
    [
        ("postgresql://u:p@h/inventory", "DB_URL should begin postgresql+asyncpg://, not postgresql://"),
        ("mysql+pymysql://u:p@h/inventory", "DB_URL should begin mysql+asyncmy://, not mysql+pymysql://"),
        ("oracle+oracledb://u:p@h/inventory", "'oracle' is none of them"),
        ("sqlite:///:memory:", "DB_URL should begin sqlite+aiosqlite://, not sqlite://"),
    ],
)
def test_a_url_the_store_cannot_run_on_is_named_at_composition(url: str, says: str) -> None:
    with pytest.raises(ValueError, match=re.escape(says)):
        SqlStore(url)


async def test_a_store_moved_to_base_makes_its_tables_again_on_its_next_use(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "impi.db"))
    try:
        assert await store.migrate_schema() == ("base", "0003")
        assert await store.migrate_schema("base") == ("0003", "base")
        assert await store.get_by_runtime_session("x") is None  # not "no such table"
    finally:
        await store.close()


@pytest.mark.parametrize("backend_name", SQL_BACKENDS)
async def test_the_session_note_columns_come_onto_a_database_at_the_baseline(backend_name: str, tmp_path: Path) -> None:
    """A database an earlier version brought to 0001, a conversation in it:
    0002 adds the note's columns, the conversation kept, its note empty — the
    runtime opens a fresh session once — and back at 0001 the columns go and
    the conversation stays."""
    backend = backend_for(backend_name, tmp_path)
    store = backend.open()
    assert isinstance(store, SqlStore)
    try:
        assert await store.migrate_schema("0001") == ("base", "0001")
        row = {
            "agent": "assistant", "channel_id": "ch1", "conversation_id": "c1", "kind": "dm",
            "runtime_session_id": "assistant--c1", "created_at": "2026-12-01T00:00:00+00:00",
            "last_active": "2026-12-01T00:00:00+00:00",
        }
        # Past the store's own connection, which would bring the tables up to date first.
        async with store._engine.begin() as connection:  # noqa: SLF001 - the database as the earlier version left it
            await connection.execute(
                text(f"INSERT INTO sessions ({', '.join(row)}) VALUES ({', '.join(':' + name for name in row)})"), row,
            )
        assert await store.migrate_schema("0002") == ("0001", "0002")
        [record] = await store.list()
        assert record.runtime_session_id == "assistant--c1" and record.last_active == "2026-12-01T00:00:00+00:00"
        assert await store.session_note("assistant", "assistant--c1") is None
        await store.note_resume_id("assistant", "assistant--c1", "sess-1")
        assert (await store.session_note("assistant", "assistant--c1") or SessionNote()).resume_id == "sess-1"
        assert await store.migrate_schema("0001") == ("0003", "0001")  # its use brought it up to date
        async with store._engine.connect() as connection:  # noqa: SLF001 - the store's next use would move it up again
            kept = (await connection.exec_driver_sql("SELECT runtime_session_id FROM sessions")).all()
            columns = {column["name"] for column in await connection.run_sync(lambda sync: inspect(sync).get_columns("sessions"))}
        assert [tuple(row) for row in kept] == [("assistant--c1",)]
        assert not columns & {"resume_id", "session_mode", "resume_noted_at"} and "last_gateway" in columns
    finally:
        await store.close()
        backend.cleanup()


@pytest.mark.skipif("mysql" not in SQL_BACKENDS, reason="no MySQL server in this environment")
async def test_mysql_runs_at_read_committed(tmp_path: Path) -> None:
    """Under MySQL's default REPEATABLE READ two replicas racing to insert one
    lease deadlock where they should simply collide; the store would still
    come out right (a deadlock is a lost race), but every race would cost a
    rollback and a wait."""
    backend = backend_for("mysql", tmp_path)
    store = backend.open()
    assert isinstance(store, SqlStore)
    try:
        assert await run_sql(store, "SELECT @@transaction_isolation") == [("READ-COMMITTED",)]
    finally:
        await store.close()
        backend.cleanup()


async def test_an_adoption_that_fails_half_way_leaves_the_file_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite's driver commits DDL statement by statement unless told not to: a
    failure after the tables were moved aside would leave a file no start
    could open, and no copy after the first. The adoption is one transaction,
    so a failure leaves the old file whole, and the next start adopts it."""
    db = tmp_path / "impi.db"
    legacy_sqlite(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO processed_posts (agent, post_id, seen_at) VALUES ('assistant','p1','2026-01-01')"
        )
        conn.commit()
        before = sorted(conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall(), key=str)
    def fails(bind: object, name: str) -> None:
        raise RuntimeError("the disk filled up")

    real_scripts = migrate._scripts  # noqa: SLF001 - the revision Alembic loads is the one to break

    def scripts_with_a_failing_refill() -> ScriptDirectory:
        scripts = real_scripts()
        baseline = scripts.get_revision("0001")
        assert baseline is not None
        monkeypatch.setattr(baseline.module, "_refill", fails)
        return scripts

    monkeypatch.setattr(migrate, "_scripts", scripts_with_a_failing_refill)
    store = SqlStore(sqlite_url(db))
    try:
        with pytest.raises(RuntimeError, match="the disk filled up"):
            await store.get_by_runtime_session("x")
    finally:
        await store.close()
    with closing(sqlite3.connect(db)) as conn:
        assert sorted(conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall(), key=str) == before

    monkeypatch.undo()
    store = SqlStore(sqlite_url(db))
    try:
        assert await store.mark_processed("assistant", "p1") is False  # adopted, the row kept
    finally:
        await store.close()
    assert len(list(tmp_path.glob("impi.db.before-sql-*.bak"))) >= 1


async def test_a_refused_adoption_leaves_no_revision_and_the_next_start_copies_the_file_again(
    tmp_path: Path,
) -> None:
    db = tmp_path / "impi.db"
    legacy_sqlite(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP INDEX IF EXISTS sessions_runtime_session_id")
        conn.executescript(
            "INSERT INTO sessions (agent, channel_id, conversation_id, kind, runtime_session_id, created_at, "
            "last_active) VALUES ('assistant','ch','a@x','dm','assistant--a-x','t','t'),"
            "('assistant','ch','a-x','dm','assistant--a-x','t','t');"
        )
        conn.commit()
    store = SqlStore(sqlite_url(db))
    try:
        with pytest.raises(RuntimeError, match="share one runtime session key"):
            await store.get_by_runtime_session("x")
    finally:
        await store.close()
    with closing(sqlite3.connect(db)) as conn:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert VERSION_TABLE not in tables and not any(name.startswith("_legacy_") for name in tables)
    assert back_up_legacy_sqlite(db) is not None  # still a file of an earlier version


@pytest.mark.parametrize("backend_name", SQL_BACKENDS)
async def test_two_processes_starting_at_once_migrate_one_after_the_other(backend_name: str, tmp_path: Path) -> None:
    """Several replicas are what a server is for, and they start together. The
    schema lock makes the second wait for the first and find the tables at the
    newest revision, rather than create them a second time and fail."""
    backend = backend_for(backend_name, tmp_path)
    first, second = backend.open(), backend.open()
    assert isinstance(first, SqlStore) and isinstance(second, SqlStore)
    try:
        # Bounded: without the lock the two can wait on each other for good.
        await asyncio.wait_for(
            asyncio.gather(first.get_by_runtime_session("x"), second.get_by_runtime_session("x")), timeout=60
        )
    finally:
        await first.close()
        await second.close()
        backend.cleanup()


@pytest.mark.parametrize("backend_name", [name for name in SQL_BACKENDS if name != "sqlite"])
async def test_a_key_longer_than_its_column_is_refused_in_words_on_a_server(backend_name: str, tmp_path: Path) -> None:
    """A key column holds 191 characters on a server (SQLite checks no length).
    A longer one is refused as a ValueError, not a driver's error, and nothing
    is written."""
    backend = backend_for(backend_name, tmp_path)
    store = backend.open()
    assert isinstance(store, SqlStore)
    try:
        with pytest.raises(ValueError, match="does not fit its column"):
            await store.get_or_create("assistant", "ch1", "c" * 200, "dm")
        assert await run_sql(store, "SELECT count(*) FROM sessions") == [(0,)]
    finally:
        await store.close()
        backend.cleanup()


async def test_tables_at_a_revision_this_version_does_not_know_are_refused_in_words(tmp_path: Path) -> None:
    """An update rolled back without moving the tables back: the older version
    says which revision it found and which it knows, and touches nothing."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        await store.migrate_schema()
        await run_sql(store, f"UPDATE {VERSION_TABLE} SET version_num = '0999'")
        says = "at revision 0999, newer than this version knows.*newest is 0003"
        with pytest.raises(RuntimeError, match=says):
            await store.migrate_schema()
        reopened = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
        try:
            with pytest.raises(RuntimeError, match=says):
                await reopened.get_by_runtime_session("x")
        finally:
            await reopened.close()
        assert await run_sql(store, f"SELECT version_num FROM {VERSION_TABLE}") == [("0999",)]
    finally:
        await store.close()


@pytest.mark.parametrize("backend_name", [name for name in SQL_BACKENDS if name != "sqlite"])
async def test_a_schema_lock_held_too_long_is_refused_in_words_and_given_once_released(
    backend_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PostgreSQL waits for the schema lock as long as MySQL does, not forever."""
    monkeypatch.setattr(dialect, "_SCHEMA_LOCK_WAIT_S", 1)
    backend = backend_for(backend_name, tmp_path)
    holder, waiter = backend.open(), backend.open()
    assert isinstance(holder, SqlStore) and isinstance(waiter, SqlStore)
    try:
        async with dialect.schema_transaction(holder._engine):
            with pytest.raises(RuntimeError, match="has held the schema lock for 1 s"):
                async with asyncio.timeout(30), dialect.schema_transaction(waiter._engine):
                    pass
        async with asyncio.timeout(30), dialect.schema_transaction(waiter._engine):
            pass
    finally:
        await holder.close()
        await waiter.close()
        backend.cleanup()


@pytest.mark.parametrize("backend_name", [name for name in SQL_BACKENDS if name != "sqlite"])
async def test_a_nul_in_text_is_refused_naming_the_field_on_postgresql(backend_name: str, tmp_path: Path) -> None:
    backend = backend_for(backend_name, tmp_path)
    store = backend.open()
    assert isinstance(store, SqlStore)
    try:
        info = AgentInfo(name="assistant", role="", description="bad\x00text", username="bot1", user_id="u1")
        if backend_name == "postgres":
            with pytest.raises(ValueError, match="agents: description holds a NUL character"):
                await store.upsert_agent(info)
        else:
            await store.upsert_agent(info)  # MySQL keeps it
    finally:
        await store.close()
        backend.cleanup()


@pytest.mark.parametrize("backend_name", SQL_BACKENDS)
async def test_the_grant_answers_column_comes_onto_a_database_at_0002(backend_name: str, tmp_path: Path) -> None:
    """A window opened before cards had fields: 0003 adds where a window keeps
    a person's answers, the window kept with none; back at 0002 the column goes."""
    from crucible.store.base import ApprovalGrant

    backend = backend_for(backend_name, tmp_path)
    store = backend.open()
    assert isinstance(store, SqlStore)
    try:
        assert await store.migrate_schema("0002") == ("base", "0002")
        row = {"id": "gr_1", "kind": "tool", "principal": "assistant", "scope": "deploy@s1", "granted_by": "u1",
               "granted_at": "2026-12-01T00:00:00+00:00", "expires_at": "2999-01-01T00:00:00+00:00"}
        async with store._engine.begin() as connection:  # noqa: SLF001 - the database as the earlier version left it
            await connection.execute(
                text(f"INSERT INTO approval_grants ({', '.join(row)}) VALUES ({', '.join(':' + name for name in row)})"), row,
            )
        assert await store.migrate_schema() == ("0002", "0003")
        kept = await store.live_grant("tool", "assistant", "deploy@s1", now="2026-12-02T00:00:00+00:00")
        assert kept is not None and kept.answers == ""
        await store.create_grant(ApprovalGrant(
            id="gr_2", kind="tool", principal="assistant", scope="deploy@s2", granted_by="u1",
            granted_at="2026-12-01T00:00:00+00:00", expires_at="2999-01-01T00:00:00+00:00", answers='{"profile": "ro"}',
        ))
        answered = await store.live_grant("tool", "assistant", "deploy@s2", now="2026-12-02T00:00:00+00:00")
        assert answered is not None and answered.answers == '{"profile": "ro"}'
        assert await store.migrate_schema("0002") == ("0003", "0002")
    finally:
        await store.close()


async def test_mark_processed_dedups_per_agent(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        assert await store.mark_processed("assistant", "p1") is True
        assert await store.mark_processed("assistant", "p1") is False  # replay
        assert await store.mark_processed("developer", "p1") is True  # per agent
    finally:
        await store.close()
