# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SqlStore: the inventory on a relational database — SQLite, PostgreSQL or
MySQL — through SQLAlchemy Core.

One class composes the facets, one module each, over one engine; each facet
adds its own tables to the shared ``MetaData`` (``schema.py``), and the
numbered revisions in ``migrations/`` move a database along them. Which
database is the URL's business alone: a facet writes portable Core, and what
must differ between the databases lives in ``dialect.py``; adopting a SQLite
file of an earlier version is the baseline revision's (``migrate.py`` copies
it aside first).
"""

from __future__ import annotations

from crucible.store.sql.approvals import ApprovalStoreMixin
from crucible.store.sql.cards import HeldCardStoreMixin
from crucible.store.sql.connections import ConnectionStoreMixin
from crucible.store.sql.delegations import DelegationStoreMixin
from crucible.store.sql.dialect import open_engine
from crucible.store.sql.leases import LeaseStoreMixin
from crucible.store.sql.mcp_grants import McpGrantStoreMixin
from crucible.store.sql.mcp_turns import McpTurnStoreMixin
from crucible.store.sql.owed_notices import OwedNoticeStoreMixin
from crucible.store.sql.replicas import ReplicaStoreMixin
from crucible.store.sql.sessions import SessionStoreMixin
from crucible.store.sql.tasks import TaskStoreMixin
from crucible.store.sql.traces import TraceStoreMixin
from crucible.store.sql.usage import UsageStoreMixin


class SqlStore(
    SessionStoreMixin, TaskStoreMixin, ApprovalStoreMixin, TraceStoreMixin, ConnectionStoreMixin,
    LeaseStoreMixin, ReplicaStoreMixin, HeldCardStoreMixin, OwedNoticeStoreMixin, DelegationStoreMixin,
    UsageStoreMixin, McpGrantStoreMixin, McpTurnStoreMixin,
):
    def __init__(self, url: str) -> None:
        """``url`` names the database and its driver: ``sqlite+aiosqlite:///…``
        (``dialect.sqlite_url`` makes one from a path),
        ``postgresql+asyncpg://…``, ``mysql+asyncmy://…``. No connection is
        made here — a SQLite file is created, the owner's alone, so that the
        write-ahead log beside it takes its mode — and the first operation
        brings the schema up to date."""
        self._init_engine(open_engine(url))

    async def close(self) -> None:
        await self._engine.dispose()

    def __repr__(self) -> str:
        return f"SqlStore({self._engine.url.render_as_string(hide_password=True)!r})"

