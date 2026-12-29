# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What differs between the databases the relational inventory runs on, and
nothing else: how an engine is opened, how the schema is changed under a lock
and in one piece, which file is the database's when it is one, the one
statement each spells its own way (an insert that updates a row already
there), which errors mean a write lost a race, and what PostgreSQL cannot
store.

Every facet writes portable Core; the moment one needs a word only one database
knows, it is added here, named for what it does.
"""

import hashlib
import logging
import sqlite3
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Insert, Table, event
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from crucible.private_files import private_file

logger = logging.getLogger(__name__)

SQLITE_DRIVER = "sqlite+aiosqlite"
# MySQL's codes for "this transaction lost to another": a deadlock it broke by
# rolling this one back, and a lock wait that ran out. A compare-and-swap that
# meets one has lost, exactly as when its UPDATE matched no row.
_MYSQL_LOST = {1213, 1205}
# How long a SQLite writer waits for another process holding the file's lock
# (the CLI runs beside the engine) before it fails.
SQLITE_BUSY_TIMEOUT_MS = 5000
# The name and key of the lock a schema change holds on a server, so two
# replicas starting at once migrate one after the other. Any constant will do;
# this one spells "crucible".
_SCHEMA_LOCK_KEY = 0x6372756369626C65
_SCHEMA_LOCK_NAME = "crucible_schema"
_SCHEMA_LOCK_WAIT_S = 120
# PostgreSQL's code for a lock not had within lock_timeout.
_PG_LOCK_NOT_AVAILABLE = "55P03"


def sqlite_url(path: str | Path) -> str:
    """The URL of a SQLite file, for ``open_engine``."""
    return f"{SQLITE_DRIVER}:///{Path(path)}"


# The asynchronous driver each server is reached through, and the extra that
# installs it. One each: the store's dialect code is written for these.
SERVER_DRIVERS = {"postgresql": ("asyncpg", "postgres"), "mysql": ("asyncmy", "mysql")}


def _write_ahead(cursor: Any) -> None:
    """Put a file in WAL mode. Switching needs the file to itself, and SQLite
    answers BUSY at once — not after the busy timeout — while another
    connection holds a write transaction (a store migrating the new file): so
    try again for as long as the timeout. WAL is the file's, not the
    connection's; when this one never gets it, the connection holding the file
    set it, and a file that stays in rollback mode is slower, not wrong."""
    deadline = time.monotonic() + SQLITE_BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                logger.warning("store: the SQLite file stays out of WAL mode — another connection held it")
                return
            time.sleep(0.05)


def open_engine(url: str) -> AsyncEngine:
    """An engine for ``url``, set the way the inventory needs on its database.

    SQLite: the file made the owner's alone before it is opened (the
    write-ahead log and its index take the mode it has then), WAL, a busy
    timeout. MySQL: READ COMMITTED — under its default REPEATABLE READ two
    racing inserts of one key deadlock where they should simply collide.
    """
    parsed = make_url(url)
    backend = parsed.get_backend_name()
    if backend == "sqlite":
        if parsed.drivername != SQLITE_DRIVER:
            raise ValueError(
                f"the sql store backend talks to sqlite through aiosqlite: DB_URL should begin "
                f"{SQLITE_DRIVER}://, not {parsed.drivername}:// (or STORE_BACKEND=sqlite with DB_PATH)"
            )
        database = parsed.database or ""
        if database and database != ":memory:":
            path = Path(database)
            if str(path.parent) not in ("", "."):
                path.parent.mkdir(parents=True, exist_ok=True)
            private_file(path)
        engine = create_async_engine(
            url, connect_args={"timeout": SQLITE_BUSY_TIMEOUT_MS / 1000}, hide_parameters=True
        )

        @event.listens_for(engine.sync_engine, "connect")
        def _sqlite_pragmas(connection: Any, _record: Any) -> None:
            cursor = connection.cursor()
            cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            _write_ahead(cursor)
            cursor.close()

        return engine
    if backend not in SERVER_DRIVERS:
        raise ValueError(
            f"the sql store backend runs on sqlite, postgresql or mysql; {backend!r} is none of them (DB_URL)"
        )
    driver, extra = SERVER_DRIVERS[backend]
    if parsed.get_driver_name() != driver:
        raise ValueError(
            f"the sql store backend talks to {backend} through {driver}: "
            f"DB_URL should begin {backend}+{driver}://, not {parsed.drivername}://"
        )
    try:
        if backend == "mysql":
            return create_async_engine(
                url, isolation_level="READ COMMITTED", pool_pre_ping=True, hide_parameters=True
            )
        return create_async_engine(url, pool_pre_ping=True, hide_parameters=True)
    except ModuleNotFoundError as exc:
        raise ValueError(
            f"{driver} is not installed: the {backend} database needs the {extra} extra "
            f"(crucible-kit[{extra}], or the application's own extra of that name)"
        ) from exc


def sqlite_file(engine: AsyncEngine) -> Path | None:
    """The file a SQLite engine opens; None on a server, or in memory."""
    database = engine.url.database
    if engine.dialect.name != "sqlite" or not database or database == ":memory:":
        return None
    return Path(database)


@asynccontextmanager
async def schema_transaction(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """A connection to change the schema on: in one transaction where the
    database can do DDL in one, and holding the database's lock on the schema
    for as long as it runs.

    SQLite: ``BEGIN IMMEDIATE`` on a connection the driver leaves alone —
    pysqlite would otherwise commit each ``CREATE`` and ``ALTER`` as it goes,
    so a failure half way left half a schema. PostgreSQL: one transaction under
    an advisory lock held to its end. MySQL commits every DDL statement on its
    own, so only the lock is held (a named one, for the session); a revision
    that fails there leaves what it did, and the next start says so."""
    name = engine.dialect.name
    if name == "sqlite":
        async with engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                await connection.exec_driver_sql("ROLLBACK")
                raise
            await connection.exec_driver_sql("COMMIT")
        return
    if name == "postgresql":
        async with engine.begin() as connection:
            # An advisory lock is the database's own; waiting for it is bounded
            # as MySQL's is, and the bound is lifted once it is held, so a
            # revision's own DDL waits as long as it needs.
            await connection.exec_driver_sql(f"SET LOCAL lock_timeout = '{_SCHEMA_LOCK_WAIT_S}s'")
            try:
                await connection.exec_driver_sql(f"SELECT pg_advisory_xact_lock({_SCHEMA_LOCK_KEY})")
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) == _PG_LOCK_NOT_AVAILABLE:
                    raise RuntimeError(_lock_held_too_long()) from exc
                raise
            await connection.exec_driver_sql("SET LOCAL lock_timeout = 0")
            yield connection
        return
    # MySQL's named locks are the server's, not a database's: the name carries
    # the database, so two engines on one server do not queue behind each other.
    lock = f"{_SCHEMA_LOCK_NAME}_{hashlib.sha256((engine.url.database or '').encode()).hexdigest()[:16]}"
    async with engine.connect() as connection:
        got = (await connection.exec_driver_sql("SELECT GET_LOCK(%s, %s)", (lock, _SCHEMA_LOCK_WAIT_S))).scalar()
        await connection.commit()  # the lock is the session's; the transaction below is the work's
        if got != 1:
            raise RuntimeError(_lock_held_too_long())
        try:
            async with connection.begin():
                yield connection
        finally:
            await connection.exec_driver_sql("SELECT RELEASE_LOCK(%s)", (lock,))
            await connection.commit()


def _lock_held_too_long() -> str:
    return f"another process has held the schema lock for {_SCHEMA_LOCK_WAIT_S} s; is a migration stuck?"


def upsert(
    engine: AsyncEngine,
    table: Table,
    values: Mapping[str, Any],
    keys: Sequence[str],
    keep: Sequence[str] = (),
) -> Insert:
    """INSERT ``values``, or UPDATE the row ``keys`` already name with the rest
    of them but ``keep`` (written once, when the row is made: a ``created_at``)
    — or, when nothing is left to change, keep that row."""
    changed = [name for name in values if name not in keys and name not in keep]
    name = engine.dialect.name
    if name == "mysql":
        statement = mysql.insert(table).values(**values)
        # With nothing to change, a no-op update: MySQL's way to say "keep the
        # row that is there".
        update = {column: statement.inserted[column] for column in changed} or {keys[0]: table.c[keys[0]]}
        return statement.on_duplicate_key_update(update)
    if name in ("postgresql", "sqlite"):
        statement = (postgresql if name == "postgresql" else sqlite).insert(table).values(**values)
        if not changed:
            return statement.on_conflict_do_nothing(index_elements=list(keys))
        return statement.on_conflict_do_update(
            index_elements=list(keys), set_={column: statement.excluded[column] for column in changed}
        )
    raise ValueError(f"no upsert for {name}")


def insert_or_keep(engine: AsyncEngine, table: Table, values: Mapping[str, Any], keys: Sequence[str]) -> Insert:
    """INSERT ``values`` unless a row with the same ``keys`` is already there,
    which is kept as it is."""
    name = engine.dialect.name
    if name == "mysql":
        statement = mysql.insert(table).values(**values)
        return statement.on_duplicate_key_update({keys[0]: table.c[keys[0]]})
    if name in ("postgresql", "sqlite"):
        statement = (postgresql if name == "postgresql" else sqlite).insert(table).values(**values)
        return statement.on_conflict_do_nothing(index_elements=list(keys))
    raise ValueError(f"no insert-or-keep for {name}")


def lost_race(exc: BaseException) -> bool:
    """Whether a write failed because another writer got there first: a unique
    key taken, or (MySQL) a deadlock or lock wait it was rolled back for."""
    if isinstance(exc, IntegrityError):
        return True
    if isinstance(exc, DBAPIError) and exc.orig is not None:
        args = getattr(exc.orig, "args", ())
        return bool(args) and args[0] in _MYSQL_LOST
    return False


def check_no_nul(engine: AsyncEngine, table: str, values: Mapping[str, Any]) -> None:
    """PostgreSQL stores no NUL character in text: say which field held one,
    rather than let the driver fail with no name in its words."""
    if engine.dialect.name != "postgresql":
        return
    held = [name for name, value in values.items() if isinstance(value, str) and "\x00" in value]
    if held:
        raise ValueError(f"{table}: {', '.join(held)} holds a NUL character, which PostgreSQL cannot store")
