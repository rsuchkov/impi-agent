# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The HeldCardStore facet of the relational store: one row per card a
conversation holds outside a turn of its gateway's, by post id."""

from dataclasses import asdict

from sqlalchemy import Column, Index, Table, delete, select, update

from crucible.ports.held_cards import HeldCard
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul, insert_or_keep
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, metadata

held_cards = Table(
    "held_cards", metadata,
    Column("post_id", KEY, primary_key=True),
    Column("gateway", KEY, nullable=False),
    Column("conversation", KEY, nullable=False),  # the gateway's own key for the conversation
    Column("agent", LONG_TEXT, nullable=False),
    Column("card", LONG_TEXT, nullable=False),  # the card as JSON
    Column("actions", LONG_TEXT, nullable=False),  # its controls as JSON
    Column("held_at", ISO, nullable=False),
    Index("held_cards_conversation", "gateway", "conversation", "held_at"),
)
# In the record's field order.
_COLUMNS = tuple(
    held_cards.c[name] for name in ("gateway", "conversation", "post_id", "agent", "card", "actions", "held_at")
)


class HeldCardStoreMixin(SqlBase):
    async def hold_card(self, record: HeldCard) -> None:
        values = asdict(record)
        check_no_nul(self._engine, "held_cards", values)
        async with self._begin() as connection:
            await connection.execute(insert_or_keep(self._engine, held_cards, values, ["post_id"]))
            # A rewrite changes what the card says, not when it was held.
            await connection.execute(
                update(held_cards)
                .where(held_cards.c.post_id == record.post_id)
                .values(card=record.card, actions=record.actions)
            )

    async def held_cards(self, gateway: str, conversation: str) -> list[HeldCard]:
        async with self._connect() as connection:
            rows = await connection.execute(
                select(*_COLUMNS)
                .where(held_cards.c.gateway == gateway, held_cards.c.conversation == conversation)
                .order_by(held_cards.c.held_at, held_cards.c.post_id)
            )
            return [HeldCard(*row) for row in rows]

    async def held_card(self, post_id: str) -> HeldCard | None:
        async with self._connect() as connection:
            row = (await connection.execute(select(*_COLUMNS).where(held_cards.c.post_id == post_id))).first()
        return HeldCard(*row) if row else None

    async def release_card(self, post_id: str) -> None:
        async with self._begin() as connection:
            await connection.execute(delete(held_cards).where(held_cards.c.post_id == post_id))
