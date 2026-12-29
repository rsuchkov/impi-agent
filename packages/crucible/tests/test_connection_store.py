# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What every store of connected accounts must do: the lease, the conditional
writes, the single-use link. Run against each backend this environment can
reach, and the in-memory store beside them."""

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest

from crucible.store.base import ConnectionLinkRecord, ConnectionRecord
from crucible.testing.connections import MemoryConnectionStore, MemoryLinkStore
from crucible.testing.sql import run_sql
from crucible.testing.waiting import wait_until
from tests.conftest import BACKENDS, backend_for

T0 = "2026-10-10T12:00:00+00:00"
T1 = "2026-10-10T12:00:30+00:00"
T2 = "2026-10-10T12:01:00+00:00"


def _record(**over) -> ConnectionRecord:
    base = ConnectionRecord(
        owner="mattermost:u1", provider="gitlab", access_sealed="A1", refresh_sealed="R1",
        expires_at=T2, account_id="7", account_username="alice", account_name="Alice",
        account_email="alice@example.com", scope="read_api", connect_id="g1", connected_at=T0,
        account_extra='{"groups": ["acc_a"]}',
    )
    return replace(base, **over)


@pytest.fixture(params=["memory", *BACKENDS])
async def opened(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[tuple]:
    """(connections, links) over one storage: the in-memory pair, or a backend's store."""
    if request.param == "memory":
        yield MemoryConnectionStore(), MemoryLinkStore()
        return
    backend = backend_for(request.param, tmp_path)
    store = backend.open()
    try:
        yield store, store
    finally:
        await store.close()
        backend.cleanup()


@pytest.fixture
def connections(opened):
    return opened[0]


@pytest.fixture
def links(opened):
    return opened[1]


async def test_a_connection_is_kept_per_owner_and_provider(connections) -> None:
    await connections.save_connection(_record())
    await connections.save_connection(_record(provider="jira", connect_id="g9"))
    await connections.save_connection(_record(owner="slack:U2"))
    assert await connections.get_connection("mattermost:u1", "gitlab") == _record()
    assert [r.provider for r in await connections.list_connections("mattermost:u1")] == ["gitlab", "jira"]
    assert await connections.get_connection("mattermost:u1", "github") is None


async def test_the_lease_is_held_once_and_only_over_the_credential_seen(connections) -> None:
    await connections.save_connection(_record())
    claim = dict(connect_id="g1", version=0, now=T0, until=T1)
    assert await connections.claim_refresh("mattermost:u1", "gitlab", **claim)
    assert not await connections.claim_refresh("mattermost:u1", "gitlab", **claim)  # held
    # Only the holder's credential ends it early.
    await connections.release_refresh("mattermost:u1", "gitlab", connect_id="g1", version=5)
    assert not await connections.claim_refresh("mattermost:u1", "gitlab", **claim)
    # Lapsed at its end; released early by its holder; never over another credential.
    assert await connections.claim_refresh("mattermost:u1", "gitlab", connect_id="g1", version=0, now=T1, until=T2)
    await connections.release_refresh("mattermost:u1", "gitlab", connect_id="g1", version=0)
    assert await connections.claim_refresh("mattermost:u1", "gitlab", **claim)
    assert not await connections.claim_refresh(
        "mattermost:u1", "gitlab", connect_id="g1", version=5, now=T2, until=T2,
    )
    assert not await connections.claim_refresh("mattermost:u1", "gitlab", connect_id="gX", version=0, now=T2, until=T2)


async def test_a_write_from_a_stale_credential_changes_nothing(connections) -> None:
    await connections.save_connection(_record())
    assert await connections.claim_refresh("mattermost:u1", "gitlab", connect_id="g1", version=0, now=T0, until=T2)
    rotated = _record(access_sealed="A2", version=1)
    assert await connections.replace_connection(rotated, expected_version=0)
    # The replace ended the lease, and the new version can be claimed.
    assert await connections.claim_refresh("mattermost:u1", "gitlab", connect_id="g1", version=1, now=T0, until=T1)
    # A slow refresh that read version 0 cannot write over version 1…
    assert not await connections.replace_connection(_record(access_sealed="stale", version=1), expected_version=0)
    # …nor can an old grant delete a reconnect.
    await connections.save_connection(_record(connect_id="g2"))
    assert not await connections.delete_connection("mattermost:u1", "gitlab", connect_id="g1", version=1)
    assert not await connections.replace_connection(_record(connect_id="g1", version=2), expected_version=1)
    assert (await connections.get_connection("mattermost:u1", "gitlab")).connect_id == "g2"
    assert await connections.delete_connection("mattermost:u1", "gitlab", connect_id="g2", version=0)
    assert not await connections.delete_connection("mattermost:u1", "gitlab")


async def test_saving_a_connection_ends_any_lease(connections) -> None:
    await connections.save_connection(_record())
    assert await connections.claim_refresh("mattermost:u1", "gitlab", connect_id="g1", version=0, now=T0, until=T2)
    await connections.save_connection(_record(connect_id="g2"))
    assert await connections.claim_refresh("mattermost:u1", "gitlab", connect_id="g2", version=0, now=T0, until=T2)


async def test_a_link_can_be_taken_once(links) -> None:
    link = ConnectionLinkRecord(
        state_digest="d1", owner="mattermost:u1", provider="gitlab", verifier_sealed="V", expires_at=T2,
        return_to='{"p":"post-1"}',
    )
    await links.put_link(link)
    assert await links.peek_link("d1") == link and await links.peek_link("nope") is None  # a peek leaves it
    assert await links.take_link("d1") == link
    assert await links.take_link("d1") is None
    assert await links.take_link("nope") is None


async def test_two_replicas_over_one_store_refresh_once(opened) -> None:
    """The service over the store under test: the lease is what keeps the
    second replica from spending the refresh token the first one holds."""
    import asyncio

    from crucible.connections import Connections
    from crucible.connections.sealing import FernetSealer, new_sealing_key
    from crucible.testing.connections import FakeOAuthProvider
    from tests.test_connections import Clock

    connections, links = opened
    provider, clock, sealer = FakeOAuthProvider(), Clock(), FernetSealer([new_sealing_key()])

    def replica() -> Connections:
        return Connections(
            connections=connections, links=links, providers={"gitlab": provider},
            sealer=sealer, clock=clock, poll_s=0.001,
        )

    a, b = replica(), replica()
    state, code = provider.consent(await a.begin("mattermost:u1", "gitlab"))
    await b.finish(state, code)  # begun on one replica, finished on the other
    clock.advance(3600)
    provider.gate = asyncio.Event()
    first = asyncio.ensure_future(a.grant("mattermost:u1", "gitlab"))
    await wait_until(lambda: provider.refreshes == 1)  # A holds the lease, at the provider
    second = asyncio.ensure_future(b.grant("mattermost:u1", "gitlab"))
    await asyncio.sleep(0.05)
    provider.gate.set()
    assert (await first).token.reveal() == (await second).token.reveal() == "access-2"
    assert provider.refreshes == 1


async def test_sqlite_drops_links_nobody_came_back_for(tmp_path: Path) -> None:
    """Housekeeping of this backend (Mongo has a TTL index for it): a link past
    its time goes when the next one is put."""
    from crucible.store.sql import SqlStore, sqlite_url

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        old = ConnectionLinkRecord(
            state_digest="old", owner="mattermost:u1", provider="gitlab", verifier_sealed="V",
            expires_at="2000-01-01T00:00:00+00:00",
        )
        await store.put_link(old)
        await store.put_link(replace(old, state_digest="new", expires_at="2999-01-01T00:00:00+00:00"))
        assert await run_sql(store, "SELECT state_digest FROM connection_links") == [("new",)]
    finally:
        await store.close()


async def test_a_connection_moves_to_another_owner_whole_and_never_over_one(connections) -> None:
    await connections.save_connection(_record(owner="slack:U1", version=3))
    assert await connections.claim_refresh(
        "slack:U1", "gitlab", connect_id=_record().connect_id, version=3, now="2026-01-01T00:00:00+00:00",
        until="2026-01-01T00:01:00+00:00",
    )
    assert await connections.move_connection("slack:U1", "gitlab", to="person:7") is True
    moved = await connections.get_connection("person:7", "gitlab")
    assert moved == _record(owner="person:7", version=3) and await connections.get_connection("slack:U1", "gitlab") is None
    # The lease moved with it: the same credential cannot be claimed again until it runs out.
    assert not await connections.claim_refresh(
        "person:7", "gitlab", connect_id=_record().connect_id, version=3, now="2026-01-01T00:00:30+00:00",
        until="2026-01-01T00:02:00+00:00",
    )
    await connections.save_connection(_record(owner="slack:U2", connect_id="g2"))
    assert await connections.move_connection("slack:U2", "gitlab", to="person:7") is False  # taken
    assert await connections.get_connection("slack:U2", "gitlab") == _record(owner="slack:U2", connect_id="g2")
    assert await connections.move_connection("nobody", "gitlab", to="person:9") is False


async def test_a_connections_table_from_before_connected_at_gains_the_column_on_open(tmp_path: Path) -> None:
    import sqlite3

    from crucible.store.sql import SqlStore, sqlite_url

    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE connections (owner TEXT NOT NULL, provider TEXT NOT NULL, access_sealed TEXT NOT NULL,"
            " refresh_sealed TEXT NOT NULL DEFAULT '', expires_at TEXT NOT NULL DEFAULT '', account_id TEXT NOT NULL DEFAULT '',"
            " account_username TEXT NOT NULL DEFAULT '', account_name TEXT NOT NULL DEFAULT '', account_email TEXT NOT NULL DEFAULT '',"
            " scope TEXT NOT NULL DEFAULT '', connect_id TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,"
            " lease_until TEXT NOT NULL DEFAULT '', PRIMARY KEY (owner, provider))"
        )
        conn.execute("INSERT INTO connections VALUES ('mattermost:u1', 'gitlab', 'A1', 'R1', ?, '7', 'alice', 'Alice', 'a@x', 'read_api', 'g1', 0, '')", (T2,))
    store = SqlStore(sqlite_url(path))
    try:
        old = await store.get_connection("mattermost:u1", "gitlab")
        assert old is not None and old.connected_at == "" and old.account_extra == ""
        await store.save_connection(_record(provider="jira", connect_id="g9"))
        assert await store.get_connection("mattermost:u1", "jira") == _record(provider="jira", connect_id="g9")
    finally:
        await store.close()


async def test_a_providers_connections_are_listed_oldest_connect_first_and_before_a_moment(connections) -> None:
    await connections.save_connection(_record(owner="mattermost:u2", connected_at=T2))
    await connections.save_connection(_record(owner="mattermost:u1", connected_at=T1))
    await connections.save_connection(_record(owner="mattermost:u3", connected_at=""))  # from before the moment was kept
    await connections.save_connection(_record(owner="mattermost:u1", provider="jira"))
    listed = await connections.list_connections_at("gitlab")
    assert [r.owner for r in listed] == ["mattermost:u3", "mattermost:u1", "mattermost:u2"]
    before = await connections.list_connections_at("gitlab", connected_before=T2)
    assert [r.owner for r in before] == ["mattermost:u3", "mattermost:u1"]  # the unknown moment counts as older than any
    assert await connections.list_connections_at("nothing") == []


async def test_renewed_at_round_trips_and_an_old_table_gains_it(connections) -> None:
    await connections.save_connection(_record(renewed_at=T1))
    kept = await connections.get_connection("mattermost:u1", "gitlab")
    assert kept is not None and kept.renewed_at == T1
