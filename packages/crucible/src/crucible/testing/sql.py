# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Reaching past a relational store's port in a test: a row aged by hand, a
table looked for. Only tests do this — the engine goes through the facets."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from crucible.store.sql import SqlStore


async def run_sql(store: SqlStore, statement: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """One statement in the database's own words (``?`` placeholders on
    SQLite), in a transaction of its own; the rows it returned, if any."""
    async with store._begin() as connection:  # noqa: SLF001 - a test reaching past the port on purpose
        result = await connection.exec_driver_sql(statement, params)
        return [tuple(row) for row in result.fetchall()] if result.returns_rows else []


LEGACY_SQLITE_SCHEMA = Path(__file__).parent / "sqlite_store_v0_65.sql"


def legacy_sqlite(path: Path, *trim: str) -> None:
    """A SQLite file as the v0.65.0 backend left it, with each statement of
    ``trim`` run on it after (an ``ALTER TABLE … DROP COLUMN`` makes the file
    of a version older still)."""
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(LEGACY_SQLITE_SCHEMA.read_text())
        for statement in trim:
            conn.execute(statement)
        conn.commit()
