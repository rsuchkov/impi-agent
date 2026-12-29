# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Manual session cleanup: the only way conversation memory gets deleted by
hand (``session_retention.purge_idle`` forgets it by age, ``RuntimeControl.reset``
when an application starts a conversation over).

Deletes all of a conversation in one motion — the inventory row, the runtime's
memory (what it keeps in `{session_dir}/{agent}/{runtime_session_id}/`, as
``runtimes.common.memory.conversation_memory_dir`` spells it, a runtime's note
of the session it resumes, kept on the row, and, given how the application's
runtimes forget, what they keep elsewhere), the files it
received, and the conversations the agents it asked keep for it (an agent with
``delegation_session: per_conversation`` runs this conversation's tasks under
``per_conversation_key``). Deleting only one part silently resets or orphans
memory, so don't.

Usage:
    python -m crucible.sessions_cli list [--agent X]
    python -m crucible.sessions_cli delete <agent> <conversation_id>
    python -m crucible.sessions_cli purge-idle --days N [--agent X]

The inventory path comes from this library's settings. An app that names its
database differently must say so with --db (or expose its own entry point, the
way the application's own CLI does) — otherwise this opens a file the engine
never writes and reports an empty stand.
"""

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable

from crucible.attachments import AttachmentStore
from crucible.config import Settings, load_settings
from crucible.ports.agent.session_notes import SessionNotes
from crucible.ports.delegation import per_conversation_key
from crucible.runtimes.common.memory import forget_conversation_memory, memory_kept
from crucible.session_retention import ForgetMemory, purge_idle
from crucible.store import open_store
from crucible.store.base import SessionRecord, Store
from crucible.tool_manifests import forget_session_manifest, manifests_dir

# What an application's runtime remembers of an agent's conversations where
# this disk does not hold it — a host of the agent's own: the runtime session
# ids remembered there, or None when the agent's memory is the files here.
# Raises when the place that keeps it cannot be asked.
KeptElsewhere = Callable[[str], Awaitable[frozenset[str] | None]]


class _Memory:
    """Whether a conversation's memory is kept: the files here, a runtime's
    note in the store of the session it resumes, or what the application says
    is kept elsewhere — asked once per agent."""

    def __init__(self, settings: Settings, notes: SessionNotes, kept_elsewhere: KeptElsewhere | None) -> None:
        self._settings = settings
        self._notes = notes
        self._kept_elsewhere = kept_elsewhere
        self._asked: dict[str, frozenset[str] | None | Exception] = {}

    async def kept(self, record: SessionRecord) -> bool | None:
        """None when the place that keeps it does not answer."""
        note = await self._notes.session_note(record.agent, record.runtime_session_id)
        # A note of a mode alone resumes nothing: the session's id is the memory.
        here = memory_kept(self._settings.resolved_session_dir, record.agent, record.runtime_session_id) or (
            note is not None and bool(note.resume_id)
        )
        if self._kept_elsewhere is None:
            return here
        if record.agent not in self._asked:
            try:
                self._asked[record.agent] = await self._kept_elsewhere(record.agent)
            except Exception as exc:  # noqa: BLE001 - said per conversation, the rest still listed
                self._asked[record.agent] = exc
        elsewhere = self._asked[record.agent]
        if isinstance(elsewhere, Exception):
            return None
        return here or (elsewhere is not None and record.runtime_session_id in elsewhere)

    def why_unknown(self, agent: str) -> str:
        elsewhere = self._asked.get(agent)
        return str(elsewhere) if isinstance(elsewhere, Exception) else ""


def _attachments(settings: Settings) -> AttachmentStore | None:
    if not settings.attachments_enabled:
        return None
    return AttachmentStore(
        settings.resolved_attachments_dir, max_bytes=settings.attachment_max_bytes,
        conversation_max_bytes=settings.attachment_conversation_max_bytes,
    )


async def _forget_memory(
    settings: Settings, record: SessionRecord, forget: ForgetMemory | None, memory: _Memory,
) -> str:
    """The conversation's memory, and its own tool manifest if it had one.
    Returns what there was to say of the memory: forgotten, or none kept — a
    runtime that keeps the memory elsewhere keeps its note of it here, or is
    asked. Raises what ``forget`` raises: the memory is then kept."""
    kept = await memory.kept(record)
    if forget is not None:
        await forget(record.agent, record.runtime_session_id)
    else:
        forget_conversation_memory(settings.resolved_session_dir, record.agent, record.runtime_session_id)
    forget_session_manifest(manifests_dir(settings.data_dir), record.agent, record.runtime_session_id)
    return "none kept" if kept is False else "forgotten"


async def cmd_list(
    settings: Settings, store: Store, args: argparse.Namespace, *, kept_elsewhere: KeptElsewhere | None = None,
) -> None:
    records = await store.list(args.agent)
    if not records:
        print("no sessions")
        return
    memory = _Memory(settings, store, kept_elsewhere)
    unknown: set[str] = set()
    for r in records:
        kept = await memory.kept(r)
        if kept is None:
            unknown.add(r.agent)
        said = "unknown" if kept is None else "yes" if kept else "no"
        print(
            f"{r.agent:<16} {r.kind:<8} {r.conversation_id:<28} "
            f"last_active={r.last_active} memory={said}"
        )
    for agent in sorted(unknown):
        print(f"memory of {agent}'s conversations unknown: {memory.why_unknown(agent)}", file=sys.stderr)


async def cmd_delete(
    settings: Settings, store: Store, args: argparse.Namespace, *,
    forget: ForgetMemory | None = None, kept_elsewhere: KeptElsewhere | None = None,
) -> int:
    """Forget one conversation: its memory (through ``forget`` when the
    application names how its runtimes forget, else the files), its row, the
    files it received, its tasks, and the conversations other agents keep for
    it. The memory first: one that cannot be forgotten now — kept where the
    runtime does not answer — keeps the row, so the command can be run again;
    1 then."""
    record = next((r for r in await store.list(args.agent) if r.conversation_id == args.conversation_id), None)
    if record is None:
        print(f"not found: {args.agent}/{args.conversation_id}")
        return 1
    memory = _Memory(settings, store, kept_elsewhere)
    try:
        said = await _forget_memory(settings, record, forget, memory)
    except Exception as exc:  # noqa: BLE001 - said to the operator, the row kept for another try
        print(
            f"not deleted: {record.agent}/{record.conversation_id} — its memory could not be forgotten "
            f"({exc}); run this again once its runtime answers",
            file=sys.stderr,
        )
        return 1
    await store.delete(record.agent, record.conversation_id)
    attachments = _attachments(settings)
    files = await attachments.forget(record.agent, record.conversation_id) if attachments is not None else 0
    tasks = await store.delete_tasks(record.agent, conversation_id=record.conversation_id)
    print(
        f"deleted {record.agent}/{record.conversation_id} "
        f"(memory: {said}, attachments: {files}, scheduled tasks: {tasks})"
    )
    # The conversations other agents keep for this one's tasks go with it too.
    key = per_conversation_key(record.agent, record.conversation_id)
    failed = 0
    for asked in [r for r in await store.list() if r.conversation_id == key]:
        try:
            said = await _forget_memory(settings, asked, forget, memory)
        except Exception as exc:  # noqa: BLE001 - the rest still go
            print(
                f"kept {asked.agent}'s conversation for it — its memory could not be forgotten ({exc}); "
                f"delete it as {asked.agent} {asked.conversation_id} once its runtime answers",
                file=sys.stderr,
            )
            failed += 1
            continue
        if await store.delete(asked.agent, asked.conversation_id) is None:
            continue
        files = await attachments.forget(asked.agent, asked.conversation_id) if attachments is not None else 0
        print(f"deleted {asked.agent}'s conversation for it (memory: {said}, attachments: {files})")
    return 1 if failed else 0


async def cmd_purge_idle(
    settings: Settings, store: Store, args: argparse.Namespace, *, forget: ForgetMemory | None = None,
) -> None:
    victims = await purge_idle(
        settings.resolved_session_dir, store, days=args.days, agent=args.agent,
        manifests_dir=manifests_dir(settings.data_dir), attachments=_attachments(settings), forget=forget,
    )
    # One whose memory could not be forgotten is kept and said in the log.
    if not victims:
        print(f"nothing idle for {args.days}+ days")
        return
    for record in victims:
        print(f"deleted {record.agent}/{record.conversation_id}")
    print(f"purged {len(victims)} session(s)")


def main() -> None:
    parser = argparse.ArgumentParser(prog="crucible.sessions_cli", description=__doc__)
    parser.add_argument(
        "--db", default="",
        help="which inventory to open — a file path on sqlite, a database name "
             "on mongo, unused on sql (DB_URL names it) (default: DB_NAME, or "
             "this library's own)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="list known sessions")
    p_list.add_argument("--agent", default=None)
    p_list.set_defaults(func=cmd_list)

    p_del = sub.add_parser("delete", help="delete one session (its row and its memory)")
    p_del.add_argument("agent")
    p_del.add_argument("conversation_id")
    p_del.set_defaults(func=cmd_delete)

    p_purge = sub.add_parser("purge-idle", help="delete sessions idle for N+ days")
    p_purge.add_argument("--days", type=int, required=True)
    p_purge.add_argument("--agent", default=None)
    p_purge.set_defaults(func=cmd_purge_idle)

    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args)) or 0)


async def _run(args: argparse.Namespace) -> int | None:
    settings = load_settings()
    # --db overrides the name, whatever the backend reads it as: a file path on
    # SQLite, a database name on MongoDB. Where the server is stays a setting —
    # a URL carries credentials and does not belong on a command line.
    store: Store = open_store(
        settings.store_backend,
        name=args.db or settings.resolved_db_name,
        url=settings.db_url,
        prefix=settings.db_collection_prefix,
    )
    try:
        return await args.func(settings, store, args)
    finally:
        await store.close()


if __name__ == "__main__":
    main()
