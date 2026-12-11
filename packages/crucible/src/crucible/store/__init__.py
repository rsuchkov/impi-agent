"""Bot-side persistent state: the session inventory, the agent registry,
scheduled work, approvals and processed-post dedup.

The store is an INVENTORY, not the source of truth — conversation memory lives
in the runtime's own session files. That is worth holding on to when choosing a
backend: moving this to a server makes the ENGINE able to lose its disk, and
does nothing for the memory, which still lives wherever the runtime writes.

Three backends implement the same port. SQLite is the default and needs nothing
installed; MongoDB and PostgreSQL are for a deployment that wants its state
outside the process, and each pulls in an optional dependency to get it.
"""

from collections.abc import Callable
from pathlib import Path

from crucible.store.base import (
    MONGO,
    POSTGRES,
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
    check_collection_prefix,
    derive_runtime_session_id,
)
from crucible.store.sqlite import SqliteSessionStore

# How one backend is built from the factory's arguments: (name, url, prefix).
StoreOpener = Callable[[str | Path, str, str], Store]


def _open_sqlite(name: str | Path, url: str, prefix: str) -> Store:
    # A file is nobody else's, so there is nothing for a prefix to separate.
    return SqliteSessionStore(name)


def _open_mongo(name: str | Path, url: str, prefix: str) -> Store:
    # Checked here as well as in the backend, so a bad prefix fails before the
    # optional import, with the same sentence either way.
    check_collection_prefix(prefix)
    try:
        # Deferred on purpose, and — with the Postgres opener below — the one
        # place in the library that is. Naming `crucible.store.mongo` at the top
        # would import pymongo for everyone, which is the whole thing the extra
        # exists to avoid. The two harms the rule guards against do not apply:
        # this crosses no layer (it is the same package, so import-linter loses
        # nothing), and the ImportError is not a runtime surprise — it is caught
        # here and answered with the install command, at composition, before
        # the engine serves anything.
        from crucible.store.mongo import MongoSessionStore  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - depends on how it was installed
        raise RuntimeError(
            "the mongo store backend needs the 'mongo' extra: "
            "install crucible[mongo] (or add pymongo>=4.9)"
        ) from exc
    return MongoSessionStore(url, str(name), prefix=prefix)


def _open_postgres(name: str | Path, url: str, prefix: str) -> Store:
    if prefix:
        # Not yet: a schema or a database already isolates one engine from
        # another on Postgres, natively, so a prefix would be a second way.
        raise ValueError(
            "a collection prefix (DB_COLLECTION_PREFIX) is not supported on the "
            "postgres store backend yet — give the engine a schema of its own "
            "(DB_URL=…?search_path=<schema>) or a database of its own (DB_NAME)"
        )
    try:
        # Deferred for the same reason as the Mongo import above: asyncpg is
        # the `postgres` extra's, and this is where its absence is answered.
        from crucible.store.postgres import PostgresSessionStore  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - depends on how it was installed
        raise RuntimeError(
            "the postgres store backend needs the 'postgres' extra: "
            "install crucible[postgres] (or add asyncpg>=0.30)"
        ) from exc
    return PostgresSessionStore(url, str(name))


# One entry per backend: its opener, and whether it is a server that needs a
# URL. A new backend is a new entry and a new package; the factory below does
# not change.
STORE_OPENERS: dict[str, tuple[StoreOpener, bool]] = {
    SQLITE: (_open_sqlite, False),
    MONGO: (_open_mongo, True),
    POSTGRES: (_open_postgres, True),
}


def open_store(
    backend: str = SQLITE, *, name: str | Path = "", url: str = "", prefix: str = ""
) -> Store:
    """Build the inventory a deployment asked for.

    Two arguments, and the backend decides what they mean: ``name`` is a file
    path on SQLite and a database name on a server backend, ``url`` is where the
    server is and is meaningless without one. That is the same shape the
    settings have, on purpose — a deployment names its database once and says
    what kind it is, rather than filling in one set of keys and leaving another
    set empty. ``prefix`` goes on every collection name on MongoDB, for a
    database shared with another engine or with an application's own
    collections; a file is nobody else's, so SQLite ignores it, and Postgres
    refuses one for now (a schema does the same job there).

    Plain arguments rather than a settings object: the library must not know the
    shape of the application's configuration.

    A bad backend name, a missing URL, or a server backend without its package
    fails HERE — at composition, with a sentence saying what to do. The
    alternative is an ImportError out of the middle of a turn, or worse, a store
    that opens a SQLite file nobody writes and reports an empty stand.
    """
    try:
        opener, needs_url = STORE_OPENERS[backend]
    except KeyError:
        raise ValueError(
            f"unknown store backend {backend!r} — "
            f"expected one of {', '.join(STORE_BACKENDS)}"
        ) from None
    if needs_url and not url:
        raise ValueError(f"the {backend} store backend needs a connection URL (DB_URL)")
    return opener(name, url, prefix)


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
    "SqliteSessionStore",
    "open_store",
    "STORE_BACKENDS",
    "SQLITE",
    "MONGO",
    "POSTGRES",
    "derive_runtime_session_id",
]
