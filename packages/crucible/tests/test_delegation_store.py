# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The DelegationStore facet, on every backend the environment reaches: a
task's record is written as it starts, replaced as it ends, read by its id,
and the running ones are what a restart asks for."""

from dataclasses import replace

from crucible.ports.chat.gateway import GATEWAY_SLACK
from crucible.ports.chat.types import KIND_THREAD
from crucible.ports.delegation import (
    DELEGATION_ANSWERED,
    DELEGATION_CANCELLED,
    DELEGATION_RUNNING,
)
from crucible.store.base import DelegationRecord, Store


def _record(task_id: str, **changes) -> DelegationRecord:
    base = DelegationRecord(
        id=task_id, agent="assistant", to="coder", channel_id="ch1", conversation_id="root1", kind=KIND_THREAD,
        gateway=GATEWAY_SLACK, task="Write the migration.", user_id="u-alice", status=DELEGATION_RUNNING,
        started_at="2026-11-06T10:00:00+00:00", files='["spec.md"]', attributes='{"realm": "acme"}',
    )
    return replace(base, **changes)


async def test_a_task_is_written_replaced_and_read_by_its_id(store: Store) -> None:
    assert await store.get_delegation("t1") is None
    await store.save_delegation(_record("t1"))
    assert await store.get_delegation("t1") == _record("t1")  # every field, the count as a number
    ended = _record("t1", status=DELEGATION_ANSWERED, finished_at="2026-11-06T10:01:00+00:00",
                    answer="Done.", notice="", delivered_at="2026-11-06T10:01:02+00:00",
                    to_conversation_id="delegated:t1", trusted=True, replica="r1")
    await store.save_delegation(ended)  # a second save of the id replaces
    read = await store.get_delegation("t1")
    assert read is not None and read == ended and read.trusted is True  # a flag, not a number, whatever the backend keeps


async def test_a_task_leaves_running_exactly_once(store: Store) -> None:
    await store.save_delegation(_record("t1"))
    ended = _record("t1", status=DELEGATION_ANSWERED, finished_at="2026-11-06T10:01:00+00:00", answer="Done.")
    cancelled = _record("t1", status=DELEGATION_CANCELLED, finished_at="2026-11-06T10:00:30+00:00")
    assert await store.end_delegation(cancelled) is True  # the first to end it wins
    assert await store.end_delegation(ended) is False  # the turn's own end comes second: nothing written
    assert await store.get_delegation("t1") == cancelled
    assert await store.end_delegation(_record("nope", status=DELEGATION_ANSWERED)) is False  # no such task


async def test_a_table_from_before_the_trust_columns_is_widened_on_open(tmp_path) -> None:
    import sqlite3

    from crucible.store.sql import SqlStore, sqlite_url

    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE delegations (id TEXT PRIMARY KEY, agent TEXT NOT NULL, \"to\" TEXT NOT NULL, channel_id TEXT NOT NULL,"
            " conversation_id TEXT NOT NULL, kind TEXT NOT NULL, gateway TEXT NOT NULL, task TEXT NOT NULL,"
            " user_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, started_at TEXT NOT NULL, files TEXT NOT NULL DEFAULT '',"
            " attributes TEXT NOT NULL DEFAULT '', finished_at TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '',"
            " notice TEXT NOT NULL DEFAULT '', delivered_at TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO delegations VALUES ('old1', 'assistant', 'coder', 'c', 'c', 'dm', 'slack', 't', 'u', 'answered',"
            " '2026-11-06T10:00:00+00:00', '', '', '2026-11-06T10:01:00+00:00', 'ok', '', '')"
        )
    store = SqlStore(sqlite_url(path))
    try:
        old = await store.get_delegation("old1")
        assert old is not None and old.to_conversation_id == "" and old.trusted is False and old.replica == ""
        await store.save_delegation(_record("new1", trusted=True, to_conversation_id="delegated:new1"))  # the new columns are there
        assert await store.get_delegation("new1") == _record("new1", trusted=True, to_conversation_id="delegated:new1")
    finally:
        await store.close()


async def test_the_running_tasks_are_listed_oldest_first(store: Store) -> None:
    await store.save_delegation(_record("later", started_at="2026-11-06T10:05:00+00:00"))
    await store.save_delegation(_record("first"))
    await store.save_delegation(_record("over", status=DELEGATION_ANSWERED))
    assert [r.id for r in await store.running_delegations()] == ["first", "later"]


async def test_a_conversations_tasks_are_listed_oldest_first_running_or_all(store: Store) -> None:
    await store.save_delegation(_record("later", started_at="2026-11-06T10:05:00+00:00"))
    await store.save_delegation(_record("first"))
    await store.save_delegation(_record("over", status=DELEGATION_ANSWERED, started_at="2026-11-06T09:00:00+00:00"))
    await store.save_delegation(_record("elsewhere", conversation_id="root2"))
    await store.save_delegation(_record("theirs", agent="other"))
    assert [r.id for r in await store.list_delegations("assistant", conversation_id="root1")] == ["over", "first", "later"]
    assert [r.id for r in await store.list_delegations("assistant", conversation_id="root1", running_only=True)] == ["first", "later"]
    assert await store.list_delegations("assistant", conversation_id="root3") == []
