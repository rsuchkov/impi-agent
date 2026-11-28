"""SqliteSessionStore: the concrete SessionStore over a single SQLite file.

stdlib sqlite3 wrapped in ``asyncio.to_thread`` — operations are sub-millisecond
and there is one writer (the engine), so a driver dependency isn't warranted.
Sync ``*_sync`` methods exist for the cleanup CLI.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path

from crucible.ports.chat.directory import AgentInfo
from crucible.private_files import private_file
from crucible.store import clock
from crucible.store.base import (
    FormRecord,
    GatewayAddress,
    InteractionRecord,
    SessionRecord,
    derive_runtime_session_id,
    with_gateway_address,
)
from crucible.store.sqlite.approvals import ApprovalStoreMixin
from crucible.store.sqlite.cards import HeldCardStoreMixin
from crucible.store.sqlite.connections import ConnectionStoreMixin
from crucible.store.sqlite.delegations import DelegationStoreMixin
from crucible.store.sqlite.leases import LeaseStoreMixin
from crucible.store.sqlite.mcp_grants import McpGrantStoreMixin
from crucible.store.sqlite.mcp_turns import McpTurnStoreMixin
from crucible.store.sqlite.owed_notices import OwedNoticeStoreMixin
from crucible.store.sqlite.replicas import ReplicaStoreMixin
from crucible.store.sqlite.tasks import TaskStoreMixin
from crucible.store.sqlite.traces import TraceStoreMixin
from crucible.store.sqlite.usage import UsageStoreMixin

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY,
  agent TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,   -- thread root post id, or channel id (dm/channel)
  kind TEXT NOT NULL,              -- 'thread' | 'dm' | 'channel'
  runtime_session_id TEXT NOT NULL,
  created_at TEXT NOT NULL,        -- ISO8601 UTC
  last_active TEXT NOT NULL,
  last_user_id TEXT NOT NULL DEFAULT '',  -- who last triggered a turn here
  last_engine_turn_at TEXT NOT NULL DEFAULT '',  -- when the engine last started one itself
  cut_short TEXT NOT NULL DEFAULT '',  -- what the engine knows about a turn here that was cut short
  gateways TEXT NOT NULL DEFAULT '',   -- JSON {gateway: address}: where this conversation is live
  last_gateway TEXT NOT NULL DEFAULT '',  -- the gateway the last message came through
  UNIQUE (agent, conversation_id)
);
-- agent registry snapshot (synced from profiles) + processed-post dedup:
CREATE TABLE IF NOT EXISTS agents (
  name TEXT PRIMARY KEY, role TEXT, description TEXT,
  user_id TEXT, username TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS processed_posts (
  agent TEXT NOT NULL, post_id TEXT NOT NULL,
  seen_at TEXT NOT NULL DEFAULT '',  -- when first seen; what pruning goes by
  PRIMARY KEY (agent, post_id)
);

-- widgets/forms awaiting a click:
CREATE TABLE IF NOT EXISTS pending_interactions (
  interaction_id TEXT PRIMARY KEY,
  token TEXT NOT NULL UNIQUE,
  agent TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  created_at TEXT NOT NULL,
  gateway TEXT NOT NULL DEFAULT '',
  thread_root_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS pending_forms (
  token TEXT PRIMARY KEY,
  agent TEXT NOT NULL,
  channel_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  spec TEXT NOT NULL,
  created_at TEXT NOT NULL,
  post_id TEXT NOT NULL DEFAULT '',
  handler TEXT NOT NULL DEFAULT '',
  gateway TEXT NOT NULL DEFAULT '',
  thread_root_id TEXT NOT NULL DEFAULT ''
);
"""

_INTERACTION_COLUMNS = (
    "interaction_id, token, agent, channel_id, conversation_id, kind, created_at, gateway, thread_root_id"
)
_FORM_COLUMNS = (
    "token, agent, channel_id, conversation_id, kind, spec, created_at, post_id, handler, gateway, thread_root_id"
)

# Order matches SessionRecord's fields (SessionRecord(*row)).
_COLUMNS = (
    "agent, channel_id, conversation_id, kind, runtime_session_id, "
    "created_at, last_active, last_user_id, last_engine_turn_at, cut_short, gateways, last_gateway"
)


class SqliteSessionStore(
    TaskStoreMixin, ApprovalStoreMixin, TraceStoreMixin, ConnectionStoreMixin, LeaseStoreMixin,
    ReplicaStoreMixin, HeldCardStoreMixin, OwedNoticeStoreMixin, DelegationStoreMixin, UsageStoreMixin, McpGrantStoreMixin,
    McpTurnStoreMixin,
):
    def __init__(self, db_path: str | Path) -> None:
        path = Path(db_path)
        if path.parent and str(path.parent) != ".":
            path.parent.mkdir(parents=True, exist_ok=True)
        # The inventory is the owner's alone, and is made so BEFORE it is
        # opened: the write-ahead log and its index are created beside it
        # with the mode it has at that moment.
        private_file(path)
        # One long-lived connection; to_thread hops threads, so disable the
        # same-thread check and serialize with our own lock instead.
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            # The engine is not the only writer: the CLI runs in a second
            # container against the same file. Without a busy timeout, a write
            # that lands while the other process holds the lock fails outright
            # instead of waiting the millisecond it takes.
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
            self._create_task_tables()  # the scheduler facet owns its own schema
            self._create_approval_tables()  # windows and the ledger
            self._create_trace_tables()  # one turn's tool calls, for the widget
            self._create_connection_tables()  # people's connected accounts
            self._create_lease_table()  # what must run in exactly one process
            self._create_replica_table()  # which replica serves which conversation
            self._create_held_card_table()  # cards conversations hold outside a turn
            self._create_owed_notice_table()  # notices said to a conversation with no turn running
            self._create_delegation_table()  # tasks agents handed one another
            self._create_usage_table()  # what turns cost, for the budgets
            self._create_mcp_grant_tables()  # what the MCP gateway's authorization server issued
            self._create_mcp_turn_table()  # the turns MCP clients' calls opened, for every replica
            self._create_app_tables()  # whatever the application keeps here too
            self._migrate()
            self._conn.commit()

    def _unique_runtime_key(self) -> None:
        """The runtime key is looked up on its own (a tool call names only it),
        so two conversations must never share one. The derivation guarantees it
        for every row written from now on; an old file may hold two rows the
        former, lossy coercion collided — those are named rather than silently
        kept, since letting the engine run on them is what merged two memories."""
        try:
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS sessions_runtime_session_id "
                "ON sessions (runtime_session_id)"
            )
        except sqlite3.IntegrityError as exc:
            rows = self._conn.execute(
                "SELECT runtime_session_id, agent, conversation_id FROM sessions "
                "WHERE runtime_session_id IN (SELECT runtime_session_id FROM sessions "
                "GROUP BY runtime_session_id HAVING COUNT(*) > 1) ORDER BY 1, 2, 3"
            ).fetchall()
            listed = "; ".join(f"{key}: {agent}/{conversation}" for key, agent, conversation in rows)
            raise RuntimeError(
                "two conversations share one runtime session key, which this version "
                f"refuses to run with ({listed}). Delete one of each pair with "
                "`python -m crucible.sessions_cli delete <agent> <conversation_id>` "
                "and start again"
            ) from exc

    def _create_app_tables(self) -> None:
        """Schema an application adds to this file. Empty here on purpose: the
        library's own facets are above, and a table only one application ever
        reads belongs to that application — subclass this store, mix in the
        facet, and create it here."""

    def _migrate(self) -> None:
        """Add columns absent from DBs created by older versions. Guarded so a
        second run is a no-op (CREATE TABLE IF NOT EXISTS won't ALTER)."""
        self._unique_runtime_key()
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(sessions)")}
        if "last_user_id" not in cols:
            self._conn.execute(
                "ALTER TABLE sessions ADD COLUMN last_user_id TEXT NOT NULL DEFAULT ''"
            )
        if "last_engine_turn_at" not in cols:
            self._conn.execute(
                "ALTER TABLE sessions ADD COLUMN last_engine_turn_at TEXT NOT NULL DEFAULT ''"
            )
        if "cut_short" not in cols:
            self._conn.execute("ALTER TABLE sessions ADD COLUMN cut_short TEXT NOT NULL DEFAULT ''")
        for column in ("gateways", "last_gateway"):
            if column not in cols:
                self._conn.execute(f"ALTER TABLE sessions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        interactions = {row[1] for row in self._conn.execute("PRAGMA table_info(pending_interactions)")}
        for column in ("gateway", "thread_root_id"):
            if column not in interactions:
                self._conn.execute(f"ALTER TABLE pending_interactions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        seen = {row[1] for row in self._conn.execute("PRAGMA table_info(processed_posts)")}
        if "seen_at" not in seen:
            # Rows from before the column have no date; the first prune takes
            # them all, which is right — they are older than any retention.
            self._conn.execute(
                "ALTER TABLE processed_posts ADD COLUMN seen_at TEXT NOT NULL DEFAULT ''"
            )
        form_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(pending_forms)")}
        if "post_id" not in form_cols:
            self._conn.execute(
                "ALTER TABLE pending_forms ADD COLUMN post_id TEXT NOT NULL DEFAULT ''"
            )
        if "handler" not in form_cols:
            # Empty is the agent path, so a form written before this existed
            # keeps behaving exactly as it did.
            self._conn.execute(
                "ALTER TABLE pending_forms ADD COLUMN handler TEXT NOT NULL DEFAULT ''"
            )
        for column in ("gateway", "thread_root_id"):
            if column not in form_cols:
                self._conn.execute(f"ALTER TABLE pending_forms ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")

    # -- async facade (SessionStore port) ------------------------------------

    async def get_or_create(
        self, agent: str, channel_id: str, conversation_id: str, kind: str,
        user_id: str = "", gateway: str = "",
    ) -> tuple[SessionRecord, bool]:
        return await asyncio.to_thread(
            self.get_or_create_sync, agent, channel_id, conversation_id, kind, user_id, gateway
        )

    async def touch(
        self, agent: str, conversation_id: str, user_id: str = "", *,
        engine_turn: bool = False,
    ) -> None:
        await asyncio.to_thread(
            self.touch_sync, agent, conversation_id, user_id, engine_turn=engine_turn
        )

    async def set_gateway_address(
        self, agent: str, conversation_id: str, gateway: str, address: GatewayAddress
    ) -> None:
        await asyncio.to_thread(self.set_gateway_address_sync, agent, conversation_id, gateway, address)

    async def set_cut_short(self, agent: str, conversation_id: str, note: str) -> None:
        await asyncio.to_thread(self.set_cut_short_sync, agent, conversation_id, note)

    async def list(self, agent: str | None = None) -> list[SessionRecord]:
        return await asyncio.to_thread(self.list_sync, agent)

    async def recent_engine_turns(self, agent: str, since: str) -> list[SessionRecord]:
        return await asyncio.to_thread(self.recent_engine_turns_sync, agent, since)

    async def delete(self, agent: str, conversation_id: str) -> SessionRecord | None:
        return await asyncio.to_thread(self.delete_sync, agent, conversation_id)

    async def get_by_runtime_session(self, runtime_session_id: str) -> SessionRecord | None:
        return await asyncio.to_thread(self.get_by_runtime_session_sync, runtime_session_id)

    async def prune_processed(self, *, before: str) -> int:
        return await asyncio.to_thread(self.prune_processed_sync, before)

    async def mark_processed(self, agent: str, post_id: str) -> bool:
        return await asyncio.to_thread(self.mark_processed_sync, agent, post_id)

    async def create_interaction(self, record: InteractionRecord) -> None:
        await asyncio.to_thread(self.create_interaction_sync, record)

    async def take_interaction(self, token: str) -> InteractionRecord | None:
        return await asyncio.to_thread(self.take_interaction_sync, token)

    async def create_form(self, record: FormRecord) -> None:
        await asyncio.to_thread(self.create_form_sync, record)

    async def get_form(self, token: str) -> FormRecord | None:
        return await asyncio.to_thread(self.get_form_sync, token)

    async def delete_form(self, token: str) -> None:
        await asyncio.to_thread(self.delete_form_sync, token)

    async def upsert_agent(self, info: AgentInfo) -> None:
        await asyncio.to_thread(self.upsert_agent_sync, info)

    async def list_agents(self) -> list[AgentInfo]:
        return await asyncio.to_thread(self.list_agents_sync)

    async def close(self) -> None:
        await asyncio.to_thread(self.close_sync)

    # -- sync core (also used by the cleanup CLI) -----------------------------

    def get_or_create_sync(
        self, agent: str, channel_id: str, conversation_id: str, kind: str,
        user_id: str = "", gateway: str = "",
    ) -> tuple[SessionRecord, bool]:
        now = clock.now_iso()
        runtime_session_id = derive_runtime_session_id(agent, conversation_id)
        with self._lock:
            cursor = self._conn.execute(
                f"INSERT INTO sessions ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (agent, conversation_id) DO NOTHING",
                (agent, channel_id, conversation_id, kind, runtime_session_id, now, now, user_id, "", "", "", gateway),
            )
            created = cursor.rowcount == 1
            # Refresh the last user and gateway on an existing row too, so a
            # tool called mid-turn — and the card it raises — addresses THIS
            # turn's user where they wrote from, not the one who opened the
            # conversation. (ON CONFLICT DO NOTHING keeps the `created` flag clean.)
            if not created and (user_id or gateway):
                changes = [c for c, v in (("last_user_id = ?", user_id), ("last_gateway = ?", gateway)) if v]
                self._conn.execute(
                    f"UPDATE sessions SET {', '.join(changes)} "
                    "WHERE agent = ? AND conversation_id = ?",
                    (*(v for v in (user_id, gateway) if v), agent, conversation_id),
                )
            self._conn.commit()
            row = self._conn.execute(
                f"SELECT {_COLUMNS} FROM sessions WHERE agent = ? AND conversation_id = ?",
                (agent, conversation_id),
            ).fetchone()
        return SessionRecord(*row), created

    def touch_sync(
        self, agent: str, conversation_id: str, user_id: str = "", *,
        engine_turn: bool = False,
    ) -> None:
        now = clock.now_iso()
        changes = ["last_active = ?"]
        values: list[str] = [now]
        if user_id:
            changes.append("last_user_id = ?")
            values.append(user_id)
        if engine_turn:
            changes.append("last_engine_turn_at = ?")
            values.append(now)
        with self._lock:
            self._conn.execute(
                f"UPDATE sessions SET {', '.join(changes)} WHERE agent = ? AND conversation_id = ?",
                (*values, agent, conversation_id),
            )
            self._conn.commit()

    def set_gateway_address_sync(
        self, agent: str, conversation_id: str, gateway: str, address: GatewayAddress
    ) -> None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_COLUMNS} FROM sessions WHERE agent = ? AND conversation_id = ?",
                (agent, conversation_id),
            ).fetchone()
            if row is None:
                return
            self._conn.execute(
                "UPDATE sessions SET gateways = ? WHERE agent = ? AND conversation_id = ?",
                (with_gateway_address(SessionRecord(*row), gateway, address), agent, conversation_id),
            )
            self._conn.commit()

    def set_cut_short_sync(self, agent: str, conversation_id: str, note: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET cut_short = ? WHERE agent = ? AND conversation_id = ?",
                (note, agent, conversation_id),
            )
            self._conn.commit()

    def recent_engine_turns_sync(self, agent: str, since: str) -> list[SessionRecord]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_COLUMNS} FROM sessions WHERE agent = ? AND last_engine_turn_at >= ? "
                "AND last_engine_turn_at != '' ORDER BY last_engine_turn_at DESC",
                (agent, since),
            ).fetchall()
        return [SessionRecord(*row) for row in rows]

    def list_sync(self, agent: str | None = None) -> list[SessionRecord]:
        query = f"SELECT {_COLUMNS} FROM sessions"
        params: tuple = ()
        if agent is not None:
            query += " WHERE agent = ?"
            params = (agent,)
        query += " ORDER BY last_active DESC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [SessionRecord(*row) for row in rows]

    def delete_sync(self, agent: str, conversation_id: str) -> SessionRecord | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_COLUMNS} FROM sessions WHERE agent = ? AND conversation_id = ?",
                (agent, conversation_id),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "DELETE FROM sessions WHERE agent = ? AND conversation_id = ?",
                (agent, conversation_id),
            )
            self._conn.commit()
        return SessionRecord(*row)

    def get_by_runtime_session_sync(self, runtime_session_id: str) -> SessionRecord | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_COLUMNS} FROM sessions WHERE runtime_session_id = ?",
                (runtime_session_id,),
            ).fetchone()
        return SessionRecord(*row) if row else None

    def create_interaction_sync(self, r: InteractionRecord) -> None:
        with self._lock:
            self._conn.execute(
                f"INSERT INTO pending_interactions ({_INTERACTION_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (r.interaction_id, r.token, r.agent, r.channel_id, r.conversation_id, r.kind, r.created_at, r.gateway,
                 r.thread_root_id),
            )
            self._conn.commit()

    def take_interaction_sync(self, token: str) -> InteractionRecord | None:
        # Fetch + delete atomically under the lock — one-shot, so a replayed
        # click can't fire the interaction twice.
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_INTERACTION_COLUMNS} FROM pending_interactions WHERE token = ?",
                (token,),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM pending_interactions WHERE token = ?", (token,))
            self._conn.commit()
        return InteractionRecord(*row)

    def create_form_sync(self, r: FormRecord) -> None:
        with self._lock:
            self._conn.execute(
                f"INSERT INTO pending_forms ({_FORM_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (r.token, r.agent, r.channel_id, r.conversation_id, r.kind, r.spec,
                 r.created_at, r.post_id, r.handler, r.gateway, r.thread_root_id),
            )
            self._conn.commit()

    def get_form_sync(self, token: str) -> FormRecord | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_FORM_COLUMNS} FROM pending_forms WHERE token = ?", (token,)
            ).fetchone()
        return FormRecord(*row) if row else None

    def delete_form_sync(self, token: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM pending_forms WHERE token = ?", (token,))
            self._conn.commit()

    def mark_processed_sync(self, agent: str, post_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO processed_posts (agent, post_id, seen_at) VALUES (?, ?, ?)",
                (agent, post_id, clock.now_iso()),
            )
            self._conn.commit()
        return cursor.rowcount == 1

    def prune_processed_sync(self, before: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM processed_posts WHERE seen_at < ?", (before,)
            )
            self._conn.commit()
        return cursor.rowcount

    def upsert_agent_sync(self, info: AgentInfo) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO agents (name, role, description, username, user_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (name) DO UPDATE SET role = excluded.role, "
                "description = excluded.description, username = excluded.username, "
                "user_id = excluded.user_id, updated_at = excluded.updated_at",
                (info.name, info.role, info.description, info.username, info.user_id, clock.now_iso()),
            )
            self._conn.commit()

    def list_agents_sync(self) -> list[AgentInfo]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, role, description, username, user_id FROM agents ORDER BY name"
            ).fetchall()
        return [AgentInfo(*row) for row in rows]

    def close_sync(self) -> None:
        with self._lock:
            self._conn.close()
