# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The turns MCP clients' calls opened — the McpTurnStore facet of the
relational store: one row per turn, read by its id (a task's) or as its
conversation's newest.

Two writers touch a row: the replica running the turn saves its own copy of
the record, and any replica a client reaches may set the cancel mark. A save
therefore rewrites every field but that mark, never the row as a whole.
"""

from dataclasses import asdict, fields
from typing import Any

from sqlalchemy import (
    Column,
    ColumnElement,
    Index,
    Integer,
    Row,
    Table,
    delete,
    select,
    text,
    update,
)

from crucible.ports.mcp_turns import TURN_ENDED, TURN_FAILED, McpTurnRecord
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul, insert_or_keep
from crucible.store.sql.schema import ISO, KEY, LONG_TEXT, metadata

mcp_turns = Table(
    "mcp_turns", metadata,
    Column("turn_id", KEY, primary_key=True),
    Column("conversation", KEY, nullable=False),
    Column("handle", LONG_TEXT, nullable=False),
    Column("subject", KEY, nullable=False),
    Column("client", KEY, nullable=False),
    Column("agent", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("replica", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("state", LONG_TEXT, nullable=False),
    Column("started_at", ISO, nullable=False),
    Column("updated_at", LONG_TEXT, nullable=False),
    Column("expires_at", ISO, nullable=False),
    Column("step", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("answer", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("is_error", Integer, nullable=False, server_default="0"),
    Column("request_digest", KEY, nullable=False, server_default=text("('')")),
    Column("cancel_requested", Integer, nullable=False, server_default="0"),
    Index("idx_mcp_turns_conversation", "conversation", "started_at"),
    Index("idx_mcp_turns_request", "subject", "client", "request_digest", "started_at"),
    Index("idx_mcp_turns_expires", "expires_at"),
)

_FIELDS = tuple(f.name for f in fields(McpTurnRecord))
_COLUMNS = tuple(mcp_turns.c[name] for name in _FIELDS)
# What a save rewrites on a row that exists: everything but the cancel mark,
# which another replica may have set meanwhile.
_REWRITTEN = tuple(name for name in _FIELDS if name not in ("turn_id", "cancel_requested"))


def _record(row: Row) -> McpTurnRecord:
    values = dict(zip(_FIELDS, row, strict=True))
    values["is_error"] = bool(values["is_error"])
    values["cancel_requested"] = bool(values["cancel_requested"])
    return McpTurnRecord(**values)


def _not_ended() -> ColumnElement[bool]:
    return mcp_turns.c.state.not_in(sorted(TURN_ENDED))


class McpTurnStoreMixin(SqlBase):
    """The McpTurnStore facet of the relational store."""

    async def save_mcp_turn(self, record: McpTurnRecord) -> None:
        values: dict[str, Any] = asdict(record)
        values["is_error"] = int(record.is_error)
        values["cancel_requested"] = int(record.cancel_requested)
        check_no_nul(self._engine, "mcp_turns", values)
        async with self._begin() as connection:
            # A new turn goes in whole; one already there keeps its row, and the
            # UPDATE then rewrites every field but the cancel mark — on a row
            # just inserted, with the values it already holds.
            await connection.execute(insert_or_keep(self._engine, mcp_turns, values, ["turn_id"]))
            await connection.execute(
                update(mcp_turns)
                .where(mcp_turns.c.turn_id == record.turn_id)
                .values({name: values[name] for name in _REWRITTEN})
            )

    async def get_mcp_turn(self, turn_id: str) -> McpTurnRecord | None:
        async with self._connect() as connection:
            row = (await connection.execute(select(*_COLUMNS).where(mcp_turns.c.turn_id == turn_id))).first()
        return _record(row) if row is not None else None

    async def latest_mcp_turn(self, conversation: str) -> McpTurnRecord | None:
        async with self._connect() as connection:
            row = (
                await connection.execute(
                    select(*_COLUMNS)
                    .where(mcp_turns.c.conversation == conversation)
                    .order_by(mcp_turns.c.started_at.desc(), mcp_turns.c.turn_id.desc())
                    .limit(1)
                )
            ).first()
        return _record(row) if row is not None else None

    async def find_mcp_turn(self, subject: str, client: str, request_digest: str) -> McpTurnRecord | None:
        if not request_digest:
            return None
        async with self._connect() as connection:
            row = (
                await connection.execute(
                    select(*_COLUMNS)
                    .where(
                        mcp_turns.c.subject == subject,
                        mcp_turns.c.client == client,
                        mcp_turns.c.request_digest == request_digest,
                        _not_ended(),
                    )
                    .order_by(mcp_turns.c.started_at.desc(), mcp_turns.c.turn_id.desc())
                    .limit(1)
                )
            ).first()
        return _record(row) if row is not None else None

    async def request_mcp_cancel(self, turn_id: str) -> bool:
        async with self._begin() as connection:
            marked = await connection.execute(
                update(mcp_turns).where(mcp_turns.c.turn_id == turn_id).values(cancel_requested=1)
            )
        return marked.rowcount == 1

    async def fail_mcp_turns(self, replica: str, reason: str, now: str, expires_at: str) -> int:
        check_no_nul(self._engine, "mcp_turns", {"answer": reason})
        async with self._begin() as connection:
            failed = await connection.execute(
                update(mcp_turns)
                .where(mcp_turns.c.replica == replica, _not_ended())
                .values(
                    state=TURN_FAILED, step="", answer=reason, is_error=1, updated_at=now, expires_at=expires_at
                )
            )
        return failed.rowcount

    async def purge_mcp_turns(self, now: str) -> int:
        async with self._begin() as connection:
            purged = await connection.execute(delete(mcp_turns).where(mcp_turns.c.expires_at <= now))
        return purged.rowcount
