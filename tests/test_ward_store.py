"""Secret policies in SQLite (ward/store.py).

Windows and the ledger are the library's — a second consumer, the tool gate,
turned out to want exactly the same two tables. What is here is the part only a
secret has, and therefore the part the engine must not carry: who may ask, and
on what terms.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

from crucible.store.sql import SqlStore, sqlite_url
from tests.fakes.sql import legacy_sqlite, run_sql
from ward.store import SecretPolicyRecord, WardStore
from wardline.wire import APPROVAL_ALWAYS, APPROVAL_NEVER

T0 = "2026-08-11T09:00:00+00:00"
T1 = "2026-08-11T09:15:00+00:00"


def _policy(**over) -> SecretPolicyRecord:
    base = dict(
        name="github-token", approval=APPROVAL_ALWAYS, max_grant_s=3600,
        subjects="assistant", description="release automation",
        created_at=T0, updated_at=T0,
    )
    base.update(over)
    return SecretPolicyRecord(**base)  # type: ignore[arg-type]


def _store(tmp_path: Path) -> WardStore:
    return WardStore(tmp_path / "db.sqlite")


async def test_a_policy_round_trips_with_every_field(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        await store.put_policy(_policy())
        assert await store.get_policy("github-token") == _policy()
        assert await store.list_policies() == [_policy()]
    finally:
        await store.close()


async def test_editing_a_policy_keeps_the_date_it_was_created(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        await store.put_policy(_policy())
        # An edit that says another creation date does not move the first.
        await store.put_policy(_policy(subjects="assistant,builder", created_at=T1, updated_at=T1))
        policy = await store.get_policy("github-token")
        assert policy is not None
        assert policy.subjects == "assistant,builder"
        assert policy.updated_at == T1
        assert policy.created_at == T0
    finally:
        await store.close()


async def test_subjects_is_an_allowlist_not_a_free_for_all(tmp_path: Path) -> None:
    policy = _policy(subjects="assistant, builder")
    assert policy.allows("assistant")
    assert policy.allows("builder")  # whitespace around a CSV entry is not identity
    assert not policy.allows("support")
    assert not _policy(subjects="").allows("assistant")


async def test_the_secrets_facet_coexists_with_the_others(tmp_path: Path) -> None:
    """One file, several facets: opening twice must not fight over the schema."""
    store = _store(tmp_path)
    try:
        await store.put_policy(_policy(approval=APPROVAL_NEVER))
    finally:
        await store.close()
    reopened = _store(tmp_path)
    try:
        policy = await reopened.get_policy("github-token")
        assert policy is not None and policy.approval == APPROVAL_NEVER
        assert await reopened.list_agents() == []
    finally:
        await reopened.close()


async def test_the_engine_store_has_no_table_for_these(tmp_path: Path) -> None:
    """The point of the facet living here. A plain library store carries the
    windows and the ledger — every application needs those — and nothing that
    only a broker would ever write."""
    store = SqlStore(sqlite_url(tmp_path / "engine.sqlite"))
    try:
        tables = {row[0] for row in await run_sql(store, "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "approval_grants" in tables and "approval_audit" in tables
        assert "secret_policies" not in tables
    finally:
        await store.close()


async def test_a_broker_file_from_before_the_relational_store_is_adopted_with_its_policies(tmp_path: Path) -> None:
    """The broker's own file is a SQLite file of an earlier version too: the
    library's tables in it are adopted, the policies table is ward's and kept
    as it was — and one from before command rules gains the column, empty, so
    such a policy still asks every time."""
    db = tmp_path / "ward.db"
    legacy_sqlite(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(
            "CREATE TABLE secret_policies (name TEXT PRIMARY KEY, approval TEXT NOT NULL, "
            "max_grant_s INTEGER NOT NULL DEFAULT 0, subjects TEXT NOT NULL DEFAULT '', "
            "description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
            f"INSERT INTO secret_policies VALUES ('github-token', '{APPROVAL_ALWAYS}', 3600, 'assistant', "
            f"'the bot', '{T0}', '{T0}');"
        )
        conn.commit()
    store = WardStore(db)
    try:
        policy = await store.get_policy("github-token")
        assert policy is not None and policy.subjects == "assistant" and policy.auto_commands == ""
        assert await store.get_by_runtime_session("x") is None  # the library's half adopted
    finally:
        await store.close()
    assert len(list(tmp_path.glob("ward.db.before-sql-*.bak"))) == 1


async def test_migrating_the_brokers_schema_by_hand_leaves_its_policies_reachable(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        await store.migrate_schema()
        await store.put_policy(_policy())
        assert [p.name for p in await store.list_policies()] == ["github-token"]
    finally:
        await store.close()
