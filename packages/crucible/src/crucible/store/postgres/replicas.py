"""The ReplicaStore facet of the PostgreSQL store.

One row per conversation, naming the replica that owns it. The claim is one
statement: an INSERT that, when the row is there, becomes an UPDATE only if it
is "mine, taken by force, or the owner's heartbeat has lapsed" — the heartbeat
being the lease ``replica:<id>``. The row is locked for that decision, so two
replicas cannot both win it. Who owns it afterwards is what the statement
returns, or, when it changed nothing, what the row says.
"""

from __future__ import annotations

from crucible.ports.replica import REPLICA_LEASE_PREFIX, ConversationOwner
from crucible.store import clock
from crucible.store.postgres.base import PostgresBase


class PostgresReplicaMixin(PostgresBase):
    async def claim_conversation(
        self, agent: str, conversation: str, replica: str, *, take: bool = False
    ) -> ConversationOwner:
        pool = await self._ready()
        now = clock.now_iso()
        claimed = await pool.fetchval(
            "INSERT INTO conversation_owners (agent, conversation, replica) VALUES ($1, $2, $3) "
            "ON CONFLICT (agent, conversation) DO UPDATE SET replica = excluded.replica "
            "WHERE conversation_owners.replica = excluded.replica OR $4 OR NOT EXISTS ("
            "  SELECT 1 FROM leases WHERE name = $5 || conversation_owners.replica AND until >= $6) "
            "RETURNING replica",
            agent, conversation, replica, take, REPLICA_LEASE_PREFIX, now,
        )
        if claimed is not None:
            return ConversationOwner(replica)
        owner = await pool.fetchval(
            "SELECT replica FROM conversation_owners WHERE agent = $1 AND conversation = $2",
            agent, conversation,
        )
        owner = owner or replica
        url = await self.replica_url(owner) if owner != replica else ""
        return ConversationOwner(owner, url or "")

    async def replica_url(self, replica: str) -> str | None:
        pool = await self._ready()
        # A replica is alive while its lease has not lapsed; its address is the holder.
        return await pool.fetchval(
            "SELECT owner FROM leases WHERE name = $1 AND until >= $2",
            REPLICA_LEASE_PREFIX + replica, clock.now_iso(),
        )
