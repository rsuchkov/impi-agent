# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shared plumbing for the MongoDB backend: document conversion, collection
names (and the prefix a deployment may put on them), and the lazy index build.

Records go in as their own fields — the dataclasses are already flat documents,
which is why this backend needed no reshaping of the port. Where the port's
promise costs something particular here it is written down where it happens,
not smoothed over: two places (the claim and the skip) buy atomicity with an
ordering trick instead of a transaction, and both say so.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import MISSING, fields
from typing import Any, TypeVar

from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase

T = TypeVar("T")

SESSIONS = "sessions"
INTERACTIONS = "pending_interactions"
HELD_CARDS = "held_cards"
OWED_NOTICES = "owed_notices"
FORMS = "pending_forms"
PROCESSED = "processed_posts"
AGENTS = "agents"
TASKS = "tasks"
RUNS = "task_runs"
HEARTBEAT = "scheduler_heartbeat"
GRANTS = "approval_grants"
AUDIT = "approval_audit"
TRACES = "tool_traces"
CONNECTIONS = "connections"
CONNECTION_LINKS = "connection_links"
LEASES = "leases"
CONVERSATION_OWNERS = "conversation_owners"
DELEGATIONS = "delegations"
USAGE = "usage"
MCP_AUTH_REQUESTS = "mcp_auth_requests"
MCP_GRANTS = "mcp_grants"
MCP_TURNS = "mcp_turns"

# The heartbeat is one document by construction: a reader asks for THE beat,
# so there is nothing to choose between.
HEARTBEAT_ID = 1

# What a collection prefix may be made of. Mongo itself allows more; this keeps
# a prefix something a person can read in a collection list and type into a
# shell without quoting.
_PREFIX = re.compile(r"[A-Za-z0-9_-]*")


def check_prefix(prefix: str) -> str:
    """The prefix, or a ValueError that says what is wrong with it — at
    composition, not from the first query that creates a collection."""
    if not _PREFIX.fullmatch(prefix):
        raise ValueError(
            f"collection prefix {prefix!r} may only contain letters, digits, '_' and '-' "
            "(DB_COLLECTION_PREFIX)"
        )
    return prefix


class Collections:
    """The database seen through a collection-name prefix.

    The names above are the *logical* ones — what the code and the docs say —
    and a deployment that shares one database between several engines (or with
    an application's own collections) gives each a prefix, so ``sessions``
    is stored as ``engine_sessions``. Every access goes through ``__getitem__``
    with a logical name, which is the one place the prefix is applied; the
    backend's methods never see a physical name. Empty prefix = the names as
    they are, which is the default and what every deployment so far has.
    """

    def __init__(self, db: AsyncDatabase, prefix: str = "") -> None:
        self._db = db
        self._prefix = check_prefix(prefix)

    @property
    def prefix(self) -> str:
        return self._prefix

    def __getitem__(self, name: str) -> AsyncCollection:
        return self._db[f"{self._prefix}{name}"]


def to_doc(record: object, **extra: Any) -> dict[str, Any]:
    """A frozen record as a document. Field names are kept verbatim so a person
    reading the collection sees the same names as in the code."""
    doc = {f.name: getattr(record, f.name) for f in fields(record)}  # type: ignore[arg-type]
    doc.update(extra)
    return doc


def from_doc(cls: type[T], doc: dict[str, Any]) -> T:
    """A document back as a record, ignoring whatever else the document carries
    (`_id`, and any field a newer engine added). Reading by an explicit field
    list is what lets an older engine keep working against a newer collection;
    a field this engine added since the document was written takes the
    record's default, which is what lets a newer engine read an older one."""
    values = {
        f.name: doc[f.name] if f.name in doc or f.default is MISSING else f.default
        for f in fields(cls)  # type: ignore[arg-type]
    }
    return cls(**values)  # type: ignore[call-arg]


async def create_indexes(db: Collections) -> None:
    """Every uniqueness the port relies on, as an index.

    These are not an optimisation. Each one is load-bearing: they are what makes
    `get_or_create` idempotent, a replayed post a no-op, and an occurrence
    unable to fire twice. A deployment that lost them would not slow down — it
    would double-fire.
    """
    await db[SESSIONS].create_index([("agent", 1), ("conversation_id", 1)], unique=True)
    # Looked up on its own by every tool call, so two conversations must never
    # share one. (Deployments from before the constraint drop the plain index
    # by hand first; Mongo will not change an index's options in place.)
    await db[SESSIONS].create_index([("runtime_session_id", 1)], unique=True)
    await db[SESSIONS].create_index([("last_active", -1)])
    # `recent_engine_turns`: a program polls it for a badge, so it must not
    # scan an agent's conversations every time.
    await db[SESSIONS].create_index([("agent", 1), ("last_engine_turn_at", -1)])
    await db[AGENTS].create_index([("name", 1)], unique=True)
    await db[TASKS].create_index([("agent", 1), ("conversation_id", 1), ("name", 1)])
    await db[TASKS].create_index([("agent", 1), ("created_by", 1)])
    await db[TASKS].create_index([("state", 1), ("due_at", 1)])
    await db[TASKS].create_index([("state", 1), ("next_run_at", 1)])
    await db[RUNS].create_index([("run_id", 1)], unique=True)
    # Belt and braces behind the claim's compare-and-swap: one occurrence of
    # one task gets one run, whatever the callers do.
    await db[RUNS].create_index([("task_id", 1), ("scheduled_at", 1)], unique=True)
    await db[RUNS].create_index([("notified", 1), ("status", 1), ("finished_at", 1)])
    await db[GRANTS].create_index([("kind", 1), ("principal", 1), ("scope", 1)])
    await db[AUDIT].create_index([("at", -1)])
    await db[TRACES].create_index([("finished_at", 1)])
    await db[HELD_CARDS].create_index([("gateway", 1), ("conversation", 1), ("held_at", 1)])
    await db[OWED_NOTICES].create_index([("conversation", 1), ("owed_at", 1)])
    await db[OWED_NOTICES].create_index([("owed_at", 1)])
    # One connection per person and provider: a second save is a reconnect.
    await db[CONNECTIONS].create_index([("owner", 1), ("provider", 1)], unique=True)
    await db[CONNECTIONS].create_index([("provider", 1), ("connected_at", 1)])
    # A link nobody came back for goes on its own; the service checks the
    # expiry too, since the TTL monitor runs when it runs.
    await db[CONNECTION_LINKS].create_index([("expire_at", 1)], expireAfterSeconds=0)
    # A restart asks for every task still running; nothing else scans them.
    await db[DELEGATIONS].create_index([("status", 1)])
    await db[DELEGATIONS].create_index([("agent", 1), ("conversation_id", 1), ("started_at", 1)])
    # Summed by agent since a moment before a turn; pruned by age.
    await db[USAGE].create_index([("agent", 1), ("at", 1)])
    # An authorization is found by the code it was answered with, once; a
    # grant by the token presented — the access token, unique by construction,
    # or a refresh token, current or the one before it (a reuse). Both go on
    # their own when past their time; the server checks the expiry itself.
    await db[MCP_AUTH_REQUESTS].create_index([("code_hash", 1)])
    await db[MCP_AUTH_REQUESTS].create_index([("expire_at", 1)], expireAfterSeconds=0)
    await db[MCP_GRANTS].create_index([("access_hash", 1)], unique=True)
    await db[MCP_GRANTS].create_index([("refresh_hash", 1)])
    await db[MCP_GRANTS].create_index([("previous_refresh_hash", 1)])
    await db[MCP_GRANTS].create_index([("subject", 1), ("signed_in_at", 1)])
    await db[MCP_GRANTS].create_index([("expire_at", 1)], expireAfterSeconds=0)
    # A conversation's newest turn; the same request again by the same caller;
    # gone on its own once past its time.
    await db[MCP_TURNS].create_index([("conversation", 1), ("started_at", -1)])
    await db[MCP_TURNS].create_index([("subject", 1), ("client", 1), ("request_digest", 1), ("started_at", -1)])
    await db[MCP_TURNS].create_index([("expire_at", 1)], expireAfterSeconds=0)


class MongoBase:
    """Holds the connection and builds the indexes once, on first use.

    The indexes cannot be built in ``__init__``: creating them is I/O, the
    constructor is synchronous, and the store is built during composition —
    before there is a loop to run them on. So the first operation pays for
    them, under a lock so a burst of concurrent first operations builds them
    once rather than ten times.
    """

    _db: Collections
    _indexed: bool
    _index_lock: asyncio.Lock

    async def _ready(self) -> Collections:
        if self._indexed:
            return self._db
        async with self._index_lock:
            if not self._indexed:
                await create_indexes(self._db)
                self._indexed = True
        return self._db
