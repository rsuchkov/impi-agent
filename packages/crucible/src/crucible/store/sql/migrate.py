# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The relational inventory's schema, moved along its numbered revisions by
Alembic — run from code, with no ``alembic.ini`` and no command line of its own.

Revisions live in ``migrations/versions`` as Python modules, each frozen at the
shape it was written for: a revision describes a step, not the current tables.
The engine brings its database to the newest one on first use
(``bring_up_to_date``); ``move_to`` takes an operator to a named one, back as
well as forward (the application's own command, ``--to N``). Both run inside
the transaction ``dialect.schema_transaction`` opens, which holds the
database's lock on the schema, so two processes starting at once take turns.

Alembic's revision walk is reached through two of its private methods
(``ScriptDirectory._upgrade_revs`` / ``_downgrade_revs``), which is why the
dependency is held below its next major version.

The version is kept in a table of its own name, not Alembic's default
``alembic_version``: a database the application shares with its own Alembic
history must not have the two mistaken for one another.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection

from crucible.private_files import private_file

logger = logging.getLogger(__name__)

VERSION_TABLE = "crucible_schema_version"
MIGRATIONS_DIR = Path(__file__).parent / "migrations"
HEAD = "head"
BASE = "base"  # no revision: none of the library's tables


def back_up_legacy_sqlite(path: Path) -> Path | None:
    """Copy aside a SQLite file an earlier engine made — tables, no schema
    version — before the baseline adopts it, and say where. None when there is
    nothing to adopt: no file, an empty one, or one already versioned."""
    if not path.is_file() or path.stat().st_size == 0:
        return None
    with closing(sqlite3.connect(path)) as source:
        tables = {name for (name,) in source.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "sessions" not in tables:
            return None
        # Versioned is a revision noted, not merely the table: a start that
        # failed before noting one leaves the file as legacy as it found it.
        if VERSION_TABLE in tables and source.execute(f'SELECT 1 FROM "{VERSION_TABLE}"').fetchone():
            return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        copy = path.with_name(f"{path.name}.before-sql-{stamp}.bak")
        private_file(copy)
        with closing(sqlite3.connect(copy)) as target:
            source.backup(target)  # consistent even with the write-ahead log beside it
    logger.warning("store: adopting %s, made by an earlier version; a copy of it is at %s", path, copy)
    return copy


def _scripts() -> ScriptDirectory:
    return ScriptDirectory(str(MIGRATIONS_DIR))


def _context(connection: Connection, fn: Callable[[Any, MigrationContext], Iterable[Any]] | None = None) -> MigrationContext:
    opts: dict[str, Any] = {"version_table": VERSION_TABLE}
    if fn is not None:
        opts.update(script=_scripts(), fn=fn)
    return MigrationContext.configure(connection=connection, opts=opts)


def current_revision(connection: Connection) -> str | None:
    """The revision the database is at, or None before the first."""
    return _context(connection).get_current_revision()


def newest_revision() -> str:
    """The newest revision this version of the library knows."""
    found = _scripts().get_current_head()
    assert found is not None, "no revisions in crucible/store/sql/migrations/versions"
    return found


def revisions() -> list[str]:
    """Every revision, oldest first."""
    return [script.revision for script in reversed(list(_scripts().walk_revisions()))]


def bring_up_to_date(connection: Connection) -> None:
    """Upgrade to the newest revision; nothing when already there."""
    move_to(connection, HEAD)


def move_to(connection: Connection, target: str) -> None:
    """Upgrade or downgrade to ``target`` (a revision id, ``head``, or ``base``
    for an empty schema)."""
    scripts = _scripts()
    at = current_revision(connection)
    known = revisions()
    if at is not None and at not in known:
        # An update rolled back without moving the database back first.
        raise RuntimeError(
            f"the inventory's tables are at revision {at}, newer than this version knows "
            f"(its newest is {known[-1]}): move them back to {known[-1]} with the version that "
            "wrote them (its migrate_schema), then start this one"
        )
    resolved = newest_revision() if target == HEAD else (None if target == BASE else target)
    if resolved == at:
        return
    forward = resolved is not None and (at is None or known.index(resolved) > known.index(at))

    def step(revision: Any, _migration: MigrationContext) -> Iterable[Any]:
        if forward:
            return scripts._upgrade_revs(target, revision)
        return scripts._downgrade_revs(target, revision)

    context = _context(connection, step)
    with Operations.context(context):
        context.run_migrations()
