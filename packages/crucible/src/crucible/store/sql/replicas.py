# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The ReplicaStore facet of the relational store.

One row per conversation, naming the replica that owns it. The claim is one
UPDATE whose WHERE says "mine, taken by force, or the owner's heartbeat has
lapsed" — the heartbeat being the lease ``replica:<id>`` — and, when the row is
not there, one INSERT the primary key turns into a no when another replica got
there first. Who owns it afterwards is read back in the same transaction.
"""

from sqlalchemy import Column, Table, exists, literal, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from crucible.ports.replica import REPLICA_LEASE_PREFIX, ConversationOwner
from crucible.store import clock
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import insert_or_keep
from crucible.store.sql.leases import leases
from crucible.store.sql.schema import KEY, metadata

conversation_owners = Table(
    "conversation_owners", metadata,
    Column("agent", KEY, primary_key=True),
    Column("conversation", KEY, primary_key=True),
    Column("replica", KEY, nullable=False),
)


async def _live_url(connection: AsyncConnection, replica: str, now: str) -> str | None:
    """A replica is alive while its lease has not lapsed; its address is the holder."""
    row = (
        await connection.execute(
            select(leases.c.owner).where(leases.c.name == REPLICA_LEASE_PREFIX + replica, leases.c.until >= now)
        )
    ).first()
    return row[0] if row else None


class ReplicaStoreMixin(SqlBase):
    async def claim_conversation(
        self, agent: str, conversation: str, replica: str, *, take: bool = False
    ) -> ConversationOwner:
        now = clock.now_iso()
        claimed = update(conversation_owners).where(
            conversation_owners.c.agent == agent, conversation_owners.c.conversation == conversation
        )
        if not take:
            owner_alive = exists().where(
                leases.c.name == literal(REPLICA_LEASE_PREFIX, KEY) + conversation_owners.c.replica,
                leases.c.until >= now,
            )
            claimed = claimed.where(or_(conversation_owners.c.replica == replica, not_(owner_alive)))
        async with self._begin() as connection:
            result = await connection.execute(claimed.values(replica=replica))
            if result.rowcount == 0:
                # No row, or a live owner holds it: the INSERT keeps whichever
                # row is there, a racer's included.
                await connection.execute(
                    insert_or_keep(
                        self._engine, conversation_owners,
                        {"agent": agent, "conversation": conversation, "replica": replica},
                        ["agent", "conversation"],
                    )
                )
            row = (
                await connection.execute(
                    select(conversation_owners.c.replica).where(
                        conversation_owners.c.agent == agent, conversation_owners.c.conversation == conversation
                    )
                )
            ).first()
            owner = row[0] if row else replica
            url = await _live_url(connection, owner, now) if owner != replica else ""
        return ConversationOwner(owner, url or "")

    async def replica_url(self, replica: str) -> str | None:
        async with self._connect() as connection:
            return await _live_url(connection, replica, clock.now_iso())
