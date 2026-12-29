# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shared fixtures. The store backends live here because they are the one thing
several test files need to agree on. The helpers every test that serves
something or waits on something uses (``free_port``, ``serve_app``,
``wait_until``) are shipped in ``crucible.testing``, for an application's
tests too: the suite runs in parallel, and a copy that drifts back to a fixed
port or a sleep is how it stops doing so.

A second store implementation is only trustworthy if it answers the same
questions the first one does, so the behaviour tests run against every backend
this environment can reach rather than against the one that happens to be
easiest. What stays backend-specific — a PRAGMA, a transaction, a file being
reopened — belongs in that backend's own test file, not here.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from crucible.store.base import Store
from crucible.store.sql import SqlStore, sqlite_url

# A Mongo backend needs a real server: the claim protocol rests on atomicity
# that only a server provides, and a fake would agree with us for the wrong
# reason. Tests here are offline by contract, so the Mongo pass is opt-in —
# `make test-mongo` starts one and sets this.
MONGO_URL_ENV = "MONGO_TEST_URL"
# The relational store on a server, the same way: `make test-postgres` and
# `make test-mysql` start one and set these to its URL (a database the tests
# may create others beside).
POSTGRES_URL_ENV = "POSTGRES_TEST_URL"
MYSQL_URL_ENV = "MYSQL_TEST_URL"


class StoreBackend:
    """Opens stores over ONE underlying storage, so a test can close a store and
    reopen it and still be looking at the same data."""

    name: str

    def open(self) -> Store:
        raise NotImplementedError

    def cleanup(self) -> None:
        return


class SqliteBackend(StoreBackend):
    name = "sqlite"

    def __init__(self, path: Path) -> None:
        self._path = path

    def open(self) -> Store:
        return SqlStore(sqlite_url(self._path))


def _on_a_loop_of_its_own(statement: str, url: str) -> None:
    """Run one statement on a server from a synchronous fixture: the drivers
    are async, and the test's own loop may already be running."""

    async def run() -> None:
        engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as connection:
                await connection.execute(text(statement))
        finally:
            await engine.dispose()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, run()).result()


class ServerSqlBackend(StoreBackend):
    """A database of its own per test on a PostgreSQL or MySQL server: these
    tests create, claim and delete by fixed ids."""

    def __init__(self, name: str, server_url: str) -> None:
        self.name = name
        self._server_url = server_url
        self._database = f"crucible_test_{uuid.uuid4().hex[:16]}"
        _on_a_loop_of_its_own(f"CREATE DATABASE {self._database}", server_url)

    def open(self) -> Store:
        return SqlStore(make_url(self._server_url).set(database=self._database).render_as_string(hide_password=False))

    def cleanup(self) -> None:
        _on_a_loop_of_its_own(f"DROP DATABASE IF EXISTS {self._database}", self._server_url)


class MongoBackend(StoreBackend):
    name = "mongo"

    def __init__(self, url: str, database: str, prefix: str = "") -> None:
        self._url = url
        self._database = database
        self._prefix = prefix

    def open(self) -> Store:
        from crucible.store.mongo import MongoSessionStore

        return MongoSessionStore(self._url, self._database, prefix=self._prefix)

    def cleanup(self) -> None:
        from pymongo import MongoClient

        with MongoClient(self._url) as client:
            client.drop_database(self._database)


def _backends() -> list[str]:
    names = ["sqlite"]
    if os.environ.get(MONGO_URL_ENV):
        names.append("mongo")
    if os.environ.get(POSTGRES_URL_ENV):
        names.append("postgres")
    if os.environ.get(MYSQL_URL_ENV):
        names.append("mysql")
    return names


BACKENDS = _backends()


def backend_for(name: str, tmp_path: Path) -> StoreBackend:
    """A fresh backend of that kind — for a test file whose own fixture runs a
    pass more than the backends (an in-memory store beside them, say)."""
    if name == "sqlite":
        return SqliteBackend(tmp_path / "db.sqlite")
    if name == "postgres":
        return ServerSqlBackend(name, os.environ[POSTGRES_URL_ENV])
    if name == "mysql":
        return ServerSqlBackend(name, os.environ[MYSQL_URL_ENV])
    # A database per test: these tests create, claim and delete by fixed
    # ids, and sharing one would make them depend on each other's order.
    return MongoBackend(os.environ[MONGO_URL_ENV], f"crucible_test_{uuid.uuid4().hex}")


@pytest.fixture(params=BACKENDS)
def stores(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[StoreBackend]:
    """The backend under test. Parameterised, so every behaviour test in the
    conformance files runs once per backend the environment can reach."""
    backend = backend_for(request.param, tmp_path)
    try:
        yield backend
    finally:
        backend.cleanup()


@pytest.fixture
async def store(stores: StoreBackend) -> AsyncIterator[Store]:
    """An open store, closed afterwards. Most tests want only this."""
    opened = stores.open()
    if isinstance(opened, SqlStore):
        # Its tables made before the test rather than by its first call, which
        # would otherwise land inside whatever the test times.
        await opened.migrate_schema()
    try:
        yield opened
    finally:
        await opened.close()
