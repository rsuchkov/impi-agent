"""The PostgreSQL backend: the session inventory, plus the interaction, form,
dedup and agent facets, composed with the other facets' mixins into the one
class an application constructs.

One method per port method, in the port's own order — the same order the
SQLite and Mongo packages keep — so the backends read side by side; the
conformance suite holds all three to the same answers.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from crucible.ports.chat.directory import AgentInfo
from crucible.store import clock
from crucible.store.base import (
    FormRecord,
    GatewayAddress,
    InteractionRecord,
    SessionRecord,
    derive_runtime_session_id,
    with_gateway_address,
)
from crucible.store.postgres.approvals import PostgresApprovalMixin
from crucible.store.postgres.base import RecordTable, affected_rows
from crucible.store.postgres.cards import PostgresHeldCardMixin
from crucible.store.postgres.connections import PostgresConnectionMixin
from crucible.store.postgres.delegations import PostgresDelegationMixin
from crucible.store.postgres.leases import PostgresLeaseMixin
from crucible.store.postgres.mcp_grants import PostgresMcpGrantMixin
from crucible.store.postgres.mcp_turns import PostgresMcpTurnMixin
from crucible.store.postgres.owed_notices import PostgresOwedNoticeMixin
from crucible.store.postgres.replicas import PostgresReplicaMixin
from crucible.store.postgres.tasks import PostgresTaskMixin
from crucible.store.postgres.traces import PostgresTraceMixin
from crucible.store.postgres.usage import PostgresUsageMixin


@dataclass(frozen=True)
class RegisteredAgent:
    """An agent as the registry's table keeps it: what it is registered with,
    and when. Its model is not kept, as on the other backends; a field missing
    from an older row reads as empty."""

    name: str
    updated_at: str
    role: str = ""
    description: str = ""
    username: str = ""
    user_id: str = ""


class PostgresSessionStore(
    PostgresTaskMixin, PostgresApprovalMixin, PostgresTraceMixin, PostgresConnectionMixin, PostgresLeaseMixin,
    PostgresReplicaMixin, PostgresHeldCardMixin, PostgresOwedNoticeMixin, PostgresDelegationMixin,
    PostgresUsageMixin, PostgresMcpGrantMixin, PostgresMcpTurnMixin,
):
    """The whole inventory on PostgreSQL — every facet of the ``Store`` port.

    Async all the way down, over an ``asyncpg`` pool: no thread to hop to and
    no sync core underneath.
    """

    SESSION_TABLE = RecordTable(
        SessionRecord, "sessions",
        columns=("agent", "conversation_id", "runtime_session_id", "last_active", "last_engine_turn_at"), body="body",
    )
    INTERACTION_TABLE = RecordTable(
        InteractionRecord, "pending_interactions", columns=("token", "conversation_id"), body="body"
    )
    FORM_TABLE = RecordTable(FormRecord, "pending_forms", columns=("token", "conversation_id", "post_id"), body="body")
    AGENT_TABLE = RecordTable(RegisteredAgent, "agents", columns=("name", "updated_at"), body="body")

    def __init__(self, url: str, database: str) -> None:
        self._url = url
        self._database = database
        self._pool = None
        self._pool_lock = asyncio.Lock()
        self._migrated = False

    # -- sessions -------------------------------------------------------------

    async def get_or_create(
        self, agent: str, channel_id: str, conversation_id: str, kind: str,
        user_id: str = "", gateway: str = "",
    ) -> tuple[SessionRecord, bool]:
        pool = await self._ready()
        now = clock.now_iso()
        table = self.SESSION_TABLE
        fresh = SessionRecord(
            agent=agent, channel_id=channel_id, conversation_id=conversation_id, kind=kind,
            runtime_session_id=derive_runtime_session_id(agent, conversation_id),
            created_at=now, last_active=now, last_user_id=user_id, last_engine_turn_at="",
            cut_short="", gateways="", last_gateway=gateway,
        )
        values = table.values(fresh)
        # One statement, so the row cannot go between finding it and refreshing
        # it. An existing row has its last user and gateway refreshed, so a tool
        # called mid-turn — and the card it raises — addresses THIS turn's user
        # where they wrote from, not the one who opened the conversation; an
        # empty value keeps what is there. xmax is 0 only on a row this
        # statement inserted.
        refreshed = table.merge(len(values) + 1, "last_user_id", "last_gateway", unless_empty=True)
        row = await pool.fetchrow(
            f"{table.insert} ON CONFLICT (agent, conversation_id) DO UPDATE SET {refreshed} "
            f"RETURNING {table.select}, xmax = 0 AS created",
            *values, user_id, gateway,
        )
        assert row is not None  # DO UPDATE returns the row either way
        return table.from_row(row), row["created"]

    async def touch(
        self, agent: str, conversation_id: str, user_id: str = "", *,
        engine_turn: bool = False,
    ) -> None:
        pool = await self._ready()
        await pool.execute(
            "UPDATE sessions SET last_active = $3, "
            "last_engine_turn_at = CASE WHEN $5 THEN $3 ELSE last_engine_turn_at END, "
            f"{self.SESSION_TABLE.merge(4, 'last_user_id', unless_empty=True)} "
            "WHERE agent = $1 AND conversation_id = $2",
            agent, conversation_id, clock.now_iso(), user_id, engine_turn,
        )

    async def set_gateway_address(
        self, agent: str, conversation_id: str, gateway: str, address: GatewayAddress
    ) -> None:
        pool = await self._ready()
        # Read, merge and write under the row's lock: two gateways recording
        # their address at once must both land.
        async with pool.acquire() as conn, conn.transaction():
            table = self.SESSION_TABLE
            row = await conn.fetchrow(
                f"SELECT {table.select} FROM sessions WHERE agent = $1 AND conversation_id = $2 FOR UPDATE",
                agent, conversation_id,
            )
            if row is None:
                return
            await conn.execute(
                f"UPDATE sessions SET {table.merge(3, 'gateways')} WHERE agent = $1 AND conversation_id = $2",
                agent, conversation_id,
                with_gateway_address(table.from_row(row), gateway, address),
            )

    async def set_cut_short(self, agent: str, conversation_id: str, note: str) -> None:
        pool = await self._ready()
        await pool.execute(
            f"UPDATE sessions SET {self.SESSION_TABLE.merge(3, 'cut_short')} WHERE agent = $1 AND conversation_id = $2",
            agent, conversation_id, note,
        )

    async def list(self, agent: str | None = None) -> list[SessionRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.SESSION_TABLE.select} FROM sessions WHERE $1::text IS NULL OR agent = $1 "
            "ORDER BY last_active DESC",
            agent,
        )
        return [self.SESSION_TABLE.from_row(row) for row in rows]

    async def recent_engine_turns(self, agent: str, since: str) -> list[SessionRecord]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.SESSION_TABLE.select} FROM sessions WHERE agent = $1 AND last_engine_turn_at >= $2 "
            "AND last_engine_turn_at <> '' ORDER BY last_engine_turn_at DESC",
            agent, since,
        )
        return [self.SESSION_TABLE.from_row(row) for row in rows]

    async def delete(self, agent: str, conversation_id: str) -> SessionRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(
            f"DELETE FROM sessions WHERE agent = $1 AND conversation_id = $2 RETURNING {self.SESSION_TABLE.select}",
            agent, conversation_id,
        )
        return self.SESSION_TABLE.from_row(row) if row else None

    async def get_by_runtime_session(self, runtime_session_id: str) -> SessionRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(
            f"SELECT {self.SESSION_TABLE.select} FROM sessions WHERE runtime_session_id = $1", runtime_session_id
        )
        return self.SESSION_TABLE.from_row(row) if row else None

    async def mark_processed(self, agent: str, post_id: str) -> bool:
        pool = await self._ready()
        # The pair is the key, so a replayed post inserts nothing — the whole
        # answer, in one statement.
        status = await pool.execute(
            "INSERT INTO processed_posts (agent, post_id, seen_at) VALUES ($1, $2, $3) "
            "ON CONFLICT (agent, post_id) DO NOTHING",
            agent, post_id, clock.now_iso(),
        )
        return affected_rows(status) == 1

    async def prune_processed(self, *, before: str) -> int:
        pool = await self._ready()
        return affected_rows(await pool.execute("DELETE FROM processed_posts WHERE seen_at < $1", before))

    # -- interactions and forms ------------------------------------------------

    async def create_interaction(self, record: InteractionRecord) -> None:
        pool = await self._ready()
        await pool.execute(self.INTERACTION_TABLE.insert, *self.INTERACTION_TABLE.values(record))

    async def take_interaction(self, token: str) -> InteractionRecord | None:
        pool = await self._ready()
        # One-shot: found and deleted in one statement, so a replayed click
        # cannot fire the interaction twice.
        row = await pool.fetchrow(
            f"DELETE FROM pending_interactions WHERE token = $1 RETURNING {self.INTERACTION_TABLE.select}", token
        )
        return self.INTERACTION_TABLE.from_row(row) if row else None

    async def create_form(self, record: FormRecord) -> None:
        pool = await self._ready()
        await pool.execute(self.FORM_TABLE.insert, *self.FORM_TABLE.values(record))

    async def get_form(self, token: str) -> FormRecord | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.FORM_TABLE.select} FROM pending_forms WHERE token = $1", token)
        return self.FORM_TABLE.from_row(row) if row else None

    async def delete_form(self, token: str) -> None:
        pool = await self._ready()
        await pool.execute("DELETE FROM pending_forms WHERE token = $1", token)

    # -- the agent registry ----------------------------------------------------

    async def upsert_agent(self, info: AgentInfo) -> None:
        pool = await self._ready()
        table = self.AGENT_TABLE
        registered = RegisteredAgent(
            name=info.name, updated_at=clock.now_iso(), role=info.role, description=info.description,
            username=info.username, user_id=info.user_id,
        )
        await pool.execute(
            f"{table.insert} ON CONFLICT (name) DO UPDATE SET {table.set_from_excluded(keep=('name',))}",
            *table.values(registered),
        )

    async def list_agents(self) -> list[AgentInfo]:
        pool = await self._ready()
        rows = await pool.fetch(f"SELECT {self.AGENT_TABLE.select} FROM agents ORDER BY name")
        return [
            AgentInfo(
                name=agent.name, role=agent.role, description=agent.description, username=agent.username,
                user_id=agent.user_id,
            )
            for agent in (self.AGENT_TABLE.from_row(row) for row in rows)
        ]
