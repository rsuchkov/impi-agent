# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Bot-side persistent state: the session inventory, the agent registry,
scheduled work, approvals and processed-post dedup.

The store is an INVENTORY, not the source of truth — conversation memory lives
in the runtime's own session files. That is worth holding on to when choosing a
backend: moving this to a server makes the ENGINE able to lose its disk, and
does nothing for the memory, which still lives wherever the runtime writes.

Two backends implement the same port. The relational one (``store/sql``, on
SQLAlchemy Core) runs on a SQLite file by default and on PostgreSQL or MySQL
when a URL names one; MongoDB is for a deployment that wants its state in a
document database, and pulls in an optional dependency to get it.
"""

import re
from pathlib import Path

from crucible.store.base import (
    MONGO,
    SQL,
    SQLITE,
    STORE_BACKENDS,
    ApprovalAudit,
    ApprovalGrant,
    ApprovalStore,
    InteractionRecord,
    InteractionStore,
    SchedulerHeartbeat,
    SchedulerStateStore,
    SessionRecord,
    SessionStore,
    Store,
    TaskRecord,
    TaskRunRecord,
    TaskStore,
    TraceStore,
    derive_runtime_session_id,
)
from crucible.store.sql import SqlStore, sqlite_url

# Mirrors ``crucible.store.mongo.base.check_prefix`` without importing it — that
# module pulls in pymongo, which this one must not.
_COLLECTION_PREFIX = re.compile(r"[A-Za-z0-9_-]*")


def open_store(
    backend: str = SQLITE, *, name: str | Path = "", url: str = "", prefix: str = ""
) -> Store:
    """Build the inventory a deployment asked for.

    Two arguments, and the backend decides what they mean: ``name`` is a file
    path on SQLite and a database name on MongoDB, ``url`` is where the server
    is and is meaningless without one — on ``sql`` it names the database and
    its driver as well (``postgresql+asyncpg://…/inventory``,
    ``mysql+asyncmy://…/inventory``), so ``name`` is not used. That is the same shape the settings have,
    on purpose — a deployment names its database once and says what kind it is,
    rather than filling in one set of keys and leaving another set empty.
    ``prefix`` goes on every collection name on MongoDB, for a database shared
    with another engine or with an application's own collections; a file is
    nobody else's, so SQLite ignores it, and ``sql`` refuses it — tables carry
    no prefix, a database (or a PostgreSQL role's schema) of its own does.

    Plain arguments rather than a settings object: the library must not know the
    shape of the application's configuration.

    A bad backend name, a missing URL, or Mongo without its package fails HERE —
    at composition, with a sentence saying what to do. The alternative is an
    ImportError out of the middle of a turn, or worse, a store that opens a
    SQLite file nobody writes and reports an empty stand.
    """
    if backend == SQLITE:
        return SqlStore(sqlite_url(name))
    if backend == SQL:
        if not url:
            raise ValueError(
                "the sql store backend needs a database URL with its driver (DB_URL), "
                "e.g. postgresql+asyncpg://user:password@host/inventory"
            )
        if prefix:
            # Tables have no prefix here: a database or a schema of its own is
            # what keeps two engines apart on one server.
            raise ValueError(
                "DB_COLLECTION_PREFIX is for the mongo store backend; on sql give the engine "
                "a database of its own (or, on PostgreSQL, a role of its own whose search_path "
                "is its own schema: ALTER ROLE <user> SET search_path = <schema>)"
            )
        return SqlStore(url)
    if backend != MONGO:
        raise ValueError(
            f"unknown store backend {backend!r} — "
            f"expected one of {', '.join(STORE_BACKENDS)}"
        )
    if not url:
        raise ValueError("the mongo store backend needs a connection URL (DB_URL)")
    if not _COLLECTION_PREFIX.fullmatch(prefix):
        # Checked here as well as in the backend, so a bad prefix fails before
        # the optional import, with the same sentence either way.
        raise ValueError(
            f"collection prefix {prefix!r} may only contain letters, digits, '_' and '-' "
            "(DB_COLLECTION_PREFIX)"
        )
    try:
        # Deferred on purpose, and the one place in the library that is. Naming
        # `crucible.store.mongo` at the top would import pymongo for everyone,
        # which is the whole thing the extra exists to avoid. The two harms the
        # rule guards against do not apply: this crosses no layer (it is the
        # same package, so import-linter loses nothing), and the ImportError is
        # not a runtime surprise — it is caught here and answered with the
        # install command, at composition, before the engine serves anything.
        from crucible.store.mongo import MongoSessionStore  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - depends on how it was installed
        raise RuntimeError(
            "the mongo store backend needs the 'mongo' extra: "
            "install crucible-kit[mongo] (or add pymongo>=4.9)"
        ) from exc
    return MongoSessionStore(url, str(name), prefix=prefix)

__all__ = [
    "SessionRecord",
    "SessionStore",
    "Store",
    "InteractionRecord",
    "InteractionStore",
    "SchedulerHeartbeat",
    "SchedulerStateStore",
    "ApprovalAudit",
    "ApprovalGrant",
    "ApprovalStore",
    "TaskRecord",
    "TaskRunRecord",
    "TaskStore",
    "TraceStore",
    "SqlStore",
    "open_store",
    "STORE_BACKENDS",
    "SQLITE",
    "SQL",
    "MONGO",
    "derive_runtime_session_id",
]
