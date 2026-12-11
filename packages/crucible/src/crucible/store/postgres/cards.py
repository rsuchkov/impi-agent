"""The HeldCardStore facet of the PostgreSQL store: one row per card a
conversation holds outside a turn of its gateway's, by post id."""

from __future__ import annotations

from crucible.ports.held_cards import HeldCard
from crucible.store.postgres.base import PostgresBase, RecordTable


class PostgresHeldCardMixin(PostgresBase):
    HELD_CARD_TABLE = RecordTable.of(
        HeldCard, "held_cards", columns=("post_id", "gateway", "conversation", "held_at"), body="body"
    )

    async def hold_card(self, record: HeldCard) -> None:
        pool = await self._ready()
        await pool.execute(
            f"{self.HELD_CARD_TABLE.insert()} "
            # A rewrite changes what the card says, not when it was held.
            "ON CONFLICT (post_id) DO UPDATE SET body = held_cards.body "
            "|| jsonb_build_object('card', excluded.body -> 'card', 'actions', excluded.body -> 'actions')",
            *self.HELD_CARD_TABLE.values(record),
        )

    async def held_cards(self, gateway: str, conversation: str) -> list[HeldCard]:
        pool = await self._ready()
        rows = await pool.fetch(
            f"SELECT {self.HELD_CARD_TABLE.column_list()} FROM held_cards WHERE gateway = $1 AND conversation = $2 "
            "ORDER BY held_at, post_id",
            gateway, conversation,
        )
        return [self.HELD_CARD_TABLE.from_row(row) for row in rows]

    async def held_card(self, post_id: str) -> HeldCard | None:
        pool = await self._ready()
        row = await pool.fetchrow(f"SELECT {self.HELD_CARD_TABLE.column_list()} FROM held_cards WHERE post_id = $1", post_id)
        return self.HELD_CARD_TABLE.from_row(row) if row else None

    async def release_card(self, post_id: str) -> None:
        pool = await self._ready()
        await pool.execute("DELETE FROM held_cards WHERE post_id = $1", post_id)
