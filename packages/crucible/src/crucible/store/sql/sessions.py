# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The SessionStore facet of the relational store, with the small tables that
live beside it: the agent registry snapshot (AgentStore), the answered-post
dedup, and the widgets and forms awaiting a click (InteractionStore,
FormStore).

A conversation is one ``sessions`` row, keyed by (agent, conversation_id); its
runtime key is unique on its own, since a tool call names only that, and it is
what a runtime driver's note of the conversation's session is written by
(SessionNoteStore: three columns of the row, gone with it). "Is this
new?" — a first sight of a conversation or of a post — is answered by an INSERT
a unique key lets only one writer win, in a transaction of its own, so the
loser's failed statement takes nothing else with it.
"""

from __future__ import annotations

import builtins
from dataclasses import fields
from typing import Any

from sqlalchemy import (
    Column,
    ColumnElement,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Table,
    UniqueConstraint,
    delete,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from crucible.ports.agent.session_notes import SessionNote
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
from crucible.store.sql.base import SqlBase
from crucible.store.sql.dialect import check_no_nul, lost_race, upsert
from crucible.store.sql.schema import KEY, LONG_TEXT, metadata

sessions = Table(
    "sessions", metadata,
    Column("id", Integer, primary_key=True),
    Column("agent", KEY, nullable=False),
    Column("channel_id", LONG_TEXT, nullable=False),
    Column("conversation_id", KEY, nullable=False),  # thread root post id, or channel id (dm/channel)
    Column("kind", LONG_TEXT, nullable=False),  # 'thread' | 'dm' | 'channel'
    Column("runtime_session_id", KEY, nullable=False),
    Column("created_at", LONG_TEXT, nullable=False),  # ISO8601 UTC
    Column("last_active", LONG_TEXT, nullable=False),
    Column("last_user_id", LONG_TEXT, nullable=False, server_default=text("('')")),  # who last triggered a turn here
    Column("last_engine_turn_at", LONG_TEXT, nullable=False, server_default=text("('')")),  # when the engine last started one itself
    Column("cut_short", LONG_TEXT, nullable=False, server_default=text("('')")),  # what the engine knows about a turn here that was cut short
    Column("gateways", LONG_TEXT, nullable=False, server_default=text("('')")),  # JSON {gateway: address}: where this conversation is live
    Column("last_gateway", LONG_TEXT, nullable=False, server_default=text("('')")),  # the gateway the last message came through
    # The runtime driver's note of the conversation's session (SessionNote):
    # the id the runtime resumes it by, the mode a client chose, when the id
    # was last noted. Not part of SessionRecord: only the driver reads them.
    Column("resume_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("session_mode", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("resume_noted_at", LONG_TEXT, nullable=False, server_default=text("('')")),
    UniqueConstraint("agent", "conversation_id"),
)
# The runtime key is looked up on its own (a tool call names only it), so two
# conversations must never share one; the derivation guarantees it, the index
# holds it.
Index("sessions_runtime_session_id", sessions.c.runtime_session_id, unique=True)

# The agent registry snapshot, synced from the profiles.
agents = Table(
    "agents", metadata,
    Column("name", KEY, primary_key=True),
    Column("role", LONG_TEXT),
    Column("description", LONG_TEXT),
    Column("user_id", LONG_TEXT),
    Column("username", LONG_TEXT),
    Column("updated_at", LONG_TEXT),
)

# Posts already answered, so a replayed one is not answered twice.
processed_posts = Table(
    "processed_posts", metadata,
    Column("agent", KEY, nullable=False),
    Column("post_id", KEY, nullable=False),
    Column("seen_at", LONG_TEXT, nullable=False, server_default=text("('')")),  # when first seen; what pruning goes by
    PrimaryKeyConstraint("agent", "post_id"),
)

# Widgets awaiting a click.
pending_interactions = Table(
    "pending_interactions", metadata,
    Column("interaction_id", KEY, primary_key=True),
    Column("token", KEY, nullable=False, unique=True),
    Column("agent", LONG_TEXT, nullable=False),
    Column("channel_id", LONG_TEXT, nullable=False),
    Column("conversation_id", LONG_TEXT, nullable=False),
    Column("kind", LONG_TEXT, nullable=False),
    Column("created_at", LONG_TEXT, nullable=False),
    Column("gateway", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("thread_root_id", LONG_TEXT, nullable=False, server_default=text("('')")),
)

# Forms awaiting a submission.
pending_forms = Table(
    "pending_forms", metadata,
    Column("token", KEY, primary_key=True),
    Column("agent", LONG_TEXT, nullable=False),
    Column("channel_id", LONG_TEXT, nullable=False),
    Column("conversation_id", LONG_TEXT, nullable=False),
    Column("kind", LONG_TEXT, nullable=False),
    Column("spec", LONG_TEXT, nullable=False),
    Column("created_at", LONG_TEXT, nullable=False),
    Column("post_id", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("handler", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("gateway", LONG_TEXT, nullable=False, server_default=text("('')")),
    Column("thread_root_id", LONG_TEXT, nullable=False, server_default=text("('')")),
)

# In the order of each record's fields, so a row is ``Record(*row)``.
_SESSION_COLUMNS = [sessions.c[field.name] for field in fields(SessionRecord)]
_NOTE_COLUMNS = [sessions.c[field.name] for field in fields(SessionNote)]
_INTERACTION_COLUMNS = [pending_interactions.c[field.name] for field in fields(InteractionRecord)]
_FORM_COLUMNS = [pending_forms.c[field.name] for field in fields(FormRecord)]
# AgentInfo's fields the registry keeps; the model is the application's to say.
_AGENT_COLUMNS = [agents.c.name, agents.c.role, agents.c.description, agents.c.username, agents.c.user_id]

# How often a gateway address is written again after another writer changed
# the record's addresses between the read and the write.
_ADDRESS_ATTEMPTS = 10


def _one_session(agent: str, conversation_id: str) -> ColumnElement[bool]:
    return (sessions.c.agent == agent) & (sessions.c.conversation_id == conversation_id)


def _one_runtime_session(agent: str, runtime_session_id: str) -> ColumnElement[bool]:
    return (sessions.c.agent == agent) & (sessions.c.runtime_session_id == runtime_session_id)


async def _read_session(connection: AsyncConnection, agent: str, conversation_id: str) -> SessionRecord | None:
    row = (
        await connection.execute(select(*_SESSION_COLUMNS).where(_one_session(agent, conversation_id)))
    ).first()
    return SessionRecord(*row) if row is not None else None


class SessionStoreMixin(SqlBase):
    async def _insert_new(self, table: Table, values: dict[str, Any]) -> bool:
        """INSERT a row; False when its key is already there. A plain INSERT
        whose collision is caught, in a transaction of its own, rather than an
        insert-or-keep: MySQL counts a kept row as affected, so its row count
        cannot say which happened."""
        try:
            async with self._begin() as connection:
                await connection.execute(table.insert().values(**values))
        except Exception as exc:
            if lost_race(exc):
                return False
            raise
        return True

    # -- SessionStore -----------------------------------------------------------

    async def get_or_create(
        self, agent: str, channel_id: str, conversation_id: str, kind: str,
        user_id: str = "", gateway: str = "",
    ) -> tuple[SessionRecord, bool]:
        now = clock.now_iso()
        created = await self._insert_new(sessions, {
            "agent": agent, "channel_id": channel_id, "conversation_id": conversation_id, "kind": kind,
            "runtime_session_id": derive_runtime_session_id(agent, conversation_id),
            "created_at": now, "last_active": now, "last_user_id": user_id,
            "last_engine_turn_at": "", "cut_short": "", "gateways": "", "last_gateway": gateway,
        })
        async with self._begin() as connection:
            # Refresh the last user and gateway on an existing row too, so a
            # tool called mid-turn — and the card it raises — addresses THIS
            # turn's user where they wrote from, not the one who opened the
            # conversation.
            changes = {name: value for name, value in (("last_user_id", user_id), ("last_gateway", gateway)) if value}
            if not created and changes:
                await connection.execute(
                    update(sessions).where(_one_session(agent, conversation_id)).values(**changes)
                )
            record = await _read_session(connection, agent, conversation_id)
        if record is None:
            # Deleted between the insert and the read: the caller asked for a
            # conversation that exists, so make it again.
            return await self.get_or_create(agent, channel_id, conversation_id, kind, user_id, gateway)
        return record, created

    async def touch(
        self, agent: str, conversation_id: str, user_id: str = "", *,
        engine_turn: bool = False,
    ) -> None:
        now = clock.now_iso()
        changes = {"last_active": now}
        if user_id:
            changes["last_user_id"] = user_id
        if engine_turn:
            changes["last_engine_turn_at"] = now
        async with self._begin() as connection:
            await connection.execute(update(sessions).where(_one_session(agent, conversation_id)).values(**changes))

    async def set_gateway_address(
        self, agent: str, conversation_id: str, gateway: str, address: GatewayAddress
    ) -> None:
        # A read, a merge, and a write only if nobody changed the addresses in
        # between — another gateway's address written meanwhile is kept, not
        # overwritten with this writer's older copy.
        for _ in range(_ADDRESS_ATTEMPTS):
            async with self._begin() as connection:
                record = await _read_session(connection, agent, conversation_id)
                if record is None:
                    return  # a conversation the store does not have is left alone, not created
                written = await connection.execute(
                    update(sessions)
                    .where(_one_session(agent, conversation_id), sessions.c.gateways == record.gateways)
                    .values(gateways=with_gateway_address(record, gateway, address))
                )
                if written.rowcount == 1:
                    return
        raise RuntimeError(
            f"the gateway addresses of {agent}/{conversation_id} kept changing; {gateway} was not written"
        )

    async def set_cut_short(self, agent: str, conversation_id: str, note: str) -> None:
        check_no_nul(self._engine, "sessions", {"cut_short": note})
        async with self._begin() as connection:
            await connection.execute(
                update(sessions).where(_one_session(agent, conversation_id)).values(cut_short=note)
            )

    async def list(self, agent: str | None = None) -> builtins.list[SessionRecord]:
        query = select(*_SESSION_COLUMNS)
        if agent is not None:
            query = query.where(sessions.c.agent == agent)
        # The id breaks a tie the clock's resolution leaves, the newer first.
        query = query.order_by(sessions.c.last_active.desc(), sessions.c.id.desc())
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [SessionRecord(*row) for row in rows]

    async def recent_engine_turns(self, agent: str, since: str) -> builtins.list[SessionRecord]:
        query = (
            select(*_SESSION_COLUMNS)
            .where(
                sessions.c.agent == agent,
                sessions.c.last_engine_turn_at >= since,
                sessions.c.last_engine_turn_at != "",
            )
            .order_by(sessions.c.last_engine_turn_at.desc(), sessions.c.id.desc())
        )
        async with self._connect() as connection:
            rows = (await connection.execute(query)).all()
        return [SessionRecord(*row) for row in rows]

    async def delete(self, agent: str, conversation_id: str) -> SessionRecord | None:
        async with self._begin() as connection:
            record = await _read_session(connection, agent, conversation_id)
            if record is None:
                return None
            gone = await connection.execute(delete(sessions).where(_one_session(agent, conversation_id)))
        # Whoever deleted the row returns it; a second deleter racing this one
        # read it too, but deleted nothing.
        return record if gone.rowcount == 1 else None

    async def get_by_runtime_session(self, runtime_session_id: str) -> SessionRecord | None:
        async with self._connect() as connection:
            row = (
                await connection.execute(
                    select(*_SESSION_COLUMNS).where(sessions.c.runtime_session_id == runtime_session_id)
                )
            ).first()
        return SessionRecord(*row) if row is not None else None

    async def mark_processed(self, agent: str, post_id: str) -> bool:
        return await self._insert_new(
            processed_posts, {"agent": agent, "post_id": post_id, "seen_at": clock.now_iso()}
        )

    async def prune_processed(self, *, before: str) -> int:
        async with self._begin() as connection:
            pruned = await connection.execute(delete(processed_posts).where(processed_posts.c.seen_at < before))
        return pruned.rowcount

    # -- SessionNoteStore -------------------------------------------------------

    async def session_note(self, agent: str, runtime_session_id: str) -> SessionNote | None:
        async with self._connect() as connection:
            row = (
                await connection.execute(select(*_NOTE_COLUMNS).where(_one_runtime_session(agent, runtime_session_id)))
            ).first()
        note = SessionNote(*row) if row is not None else None
        return note if note is not None and (note.resume_id or note.session_mode) else None

    async def note_resume_id(self, agent: str, runtime_session_id: str, resume_id: str) -> None:
        await self._update_session_note(agent, runtime_session_id, resume_id=resume_id, resume_noted_at=clock.now_iso())

    async def note_session_mode(self, agent: str, runtime_session_id: str, mode: str) -> None:
        await self._update_session_note(agent, runtime_session_id, session_mode=mode)

    async def forget_session_note(self, agent: str, runtime_session_id: str) -> None:
        await self._update_session_note(agent, runtime_session_id, resume_id="", session_mode="", resume_noted_at="")

    async def _update_session_note(self, agent: str, runtime_session_id: str, **changes: str) -> None:
        check_no_nul(self._engine, "sessions", changes)
        async with self._begin() as connection:
            await connection.execute(
                update(sessions).where(_one_runtime_session(agent, runtime_session_id)).values(**changes)
            )

    # -- InteractionStore -------------------------------------------------------

    async def create_interaction(self, record: InteractionRecord) -> None:
        values = {column.name: getattr(record, column.name) for column in _INTERACTION_COLUMNS}
        check_no_nul(self._engine, "pending_interactions", values)
        async with self._begin() as connection:
            await connection.execute(pending_interactions.insert().values(**values))

    async def get_interaction(self, token: str) -> InteractionRecord | None:
        async with self._connect() as connection:
            row = (
                await connection.execute(
                    select(*_INTERACTION_COLUMNS).where(pending_interactions.c.token == token)
                )
            ).first()
        return InteractionRecord(*row) if row is not None else None

    async def take_interaction(self, token: str) -> InteractionRecord | None:
        # One-shot: only the writer whose DELETE removed the row gets it, so a
        # replayed click can't fire the interaction twice.
        async with self._begin() as connection:
            row = (
                await connection.execute(
                    select(*_INTERACTION_COLUMNS).where(pending_interactions.c.token == token)
                )
            ).first()
            if row is None:
                return None
            taken = await connection.execute(delete(pending_interactions).where(pending_interactions.c.token == token))
        return InteractionRecord(*row) if taken.rowcount == 1 else None

    # -- FormStore --------------------------------------------------------------

    async def create_form(self, record: FormRecord) -> None:
        values = {column.name: getattr(record, column.name) for column in _FORM_COLUMNS}
        check_no_nul(self._engine, "pending_forms", values)
        async with self._begin() as connection:
            await connection.execute(pending_forms.insert().values(**values))

    async def get_form(self, token: str) -> FormRecord | None:
        async with self._connect() as connection:
            row = (await connection.execute(select(*_FORM_COLUMNS).where(pending_forms.c.token == token))).first()
        return FormRecord(*row) if row is not None else None

    async def delete_form(self, token: str) -> None:
        async with self._begin() as connection:
            await connection.execute(delete(pending_forms).where(pending_forms.c.token == token))

    # -- AgentStore -------------------------------------------------------------

    async def upsert_agent(self, info: AgentInfo) -> None:
        values = {
            "name": info.name, "role": info.role, "description": info.description,
            "username": info.username, "user_id": info.user_id, "updated_at": clock.now_iso(),
        }
        check_no_nul(self._engine, "agents", values)
        async with self._begin() as connection:
            await connection.execute(upsert(self._engine, agents, values, ["name"]))

    async def list_agents(self) -> builtins.list[AgentInfo]:
        async with self._connect() as connection:
            rows = (await connection.execute(select(*_AGENT_COLUMNS).order_by(agents.c.name))).all()
        return [AgentInfo(*row) for row in rows]
