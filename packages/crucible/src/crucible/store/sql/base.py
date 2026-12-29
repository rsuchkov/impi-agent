# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What every facet of the relational inventory shares: the engine, and the
schema brought up to date on first use.

Declared here and set by the composing store's ``__init__``. A facet is a mixin
of async methods over that engine; each opens its own transaction with
``self._begin()`` (or reads with ``self._connect()``), the first of which waits
for the schema — the same shape ``mongo/base.py`` gives its facets with the
lazily built indexes, and for the same reason: the store is built during
composition, before there is a loop to migrate on.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import Connection
from sqlalchemy.exc import DataError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from crucible.store.sql import migrate
from crucible.store.sql.dialect import schema_transaction, sqlite_file


class SqlBase:
    _engine: AsyncEngine
    _migrated: bool
    _migrate_lock: asyncio.Lock

    def _init_engine(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._migrated = False
        self._migrate_lock = asyncio.Lock()

    async def _ready(self) -> None:
        if self._migrated:
            return
        async with self._migrate_lock:
            if not self._migrated:
                await self._back_up_a_legacy_file()
                async with schema_transaction(self._engine) as connection:
                    await connection.run_sync(migrate.bring_up_to_date)
                    await connection.run_sync(self._create_app_tables)
                self._migrated = True

    async def _back_up_a_legacy_file(self) -> None:
        path = sqlite_file(self._engine)
        if path is not None:
            await asyncio.to_thread(migrate.back_up_legacy_sqlite, path)

    async def schema_revision(self) -> str:
        """The revision the library's tables are at; ``base`` before the first."""
        async with self._engine.connect() as connection:
            return await connection.run_sync(migrate.current_revision) or migrate.BASE

    async def revision_is_behind(self, revision: str) -> bool:
        """Whether moving to ``revision`` goes back from where the tables are."""
        known = migrate.revisions()
        at = await self.schema_revision()
        if revision == migrate.BASE:
            return at != migrate.BASE
        if at == migrate.BASE or revision not in known or at not in known:
            return False
        return known.index(revision) < known.index(at)

    async def migrate_schema(self, to: str | None = None) -> tuple[str, str]:
        """Move the library's tables to revision ``to`` — the newest when None,
        ``base`` for none at all — forward or back; the revision before and
        after (``base`` for none). The store does this on its own on first use;
        this is for doing it ahead of a rollout, or for going back before
        running an older version that knows fewer revisions. An application's
        own tables are made again on the store's next use."""
        target = migrate.HEAD if to is None else to
        if target not in (migrate.HEAD, migrate.BASE, *migrate.revisions()):
            raise ValueError(
                f"no revision {to!r}: the revisions are {', '.join(migrate.revisions())}, or {migrate.BASE}"
            )
        async with self._migrate_lock:
            await self._back_up_a_legacy_file()
            async with schema_transaction(self._engine) as connection:
                before = await connection.run_sync(migrate.current_revision)
                await connection.run_sync(migrate.move_to, target)
                after = await connection.run_sync(migrate.current_revision)
            # The next use brings the tables to the newest again (a no-op when
            # they are) and makes the application's own.
            self._migrated = False
        return before or migrate.BASE, after or migrate.BASE

    def _create_app_tables(self, connection: Connection) -> None:
        """Tables an application adds to this database, made after the
        library's own are up to date, in the same transaction. Empty here on
        purpose: a table only one application ever reads belongs to that
        application — mix its facet into a subclass of the store and create
        the table here."""

    @asynccontextmanager
    async def _begin(self) -> AsyncIterator[AsyncConnection]:
        """One transaction: committed when the block ends, rolled back when it
        raises. A value its column cannot hold — longer than a ``KEY`` on
        PostgreSQL or MySQL — is a ValueError in the database's own words
        (which name the column on MySQL), not a driver error."""
        await self._ready()
        try:
            async with self._engine.begin() as connection:
                yield connection
        except DataError as exc:
            raise ValueError(f"a value does not fit its column: {exc.orig}") from exc

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[AsyncConnection]:
        """A connection for reading."""
        await self._ready()
        async with self._engine.connect() as connection:
            yield connection
