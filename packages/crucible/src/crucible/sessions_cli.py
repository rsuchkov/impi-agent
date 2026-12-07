"""Manual session cleanup: the only way conversation memory gets deleted by
hand (``session_retention.purge_idle`` forgets it by age, ``RuntimeControl.reset``
when an application starts a conversation over).

Deletes all of a conversation in one motion — the inventory row, the runtime's
memory (what it keeps in `{session_dir}/{agent}/{runtime_session_id}/`, as
``runtimes.common.memory.conversation_memory_dir`` spells it, and, given how
the application's runtimes forget, what they keep elsewhere), the files it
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

from crucible.attachments import AttachmentStore
from crucible.config import Settings, load_settings
from crucible.ports.delegation import per_conversation_key
from crucible.runtimes.common.memory import forget_conversation_memory, memory_kept
from crucible.session_retention import ForgetMemory, purge_idle
from crucible.store import open_store
from crucible.store.base import SessionRecord, Store
from crucible.tool_manifests import forget_session_manifest, manifests_dir


def _memory_kept(settings: Settings, record: SessionRecord) -> bool:
    return memory_kept(settings.resolved_session_dir, record.agent, record.runtime_session_id)


def _attachments(settings: Settings) -> AttachmentStore | None:
    if not settings.attachments_enabled:
        return None
    return AttachmentStore(
        settings.resolved_attachments_dir, max_bytes=settings.attachment_max_bytes,
        conversation_max_bytes=settings.attachment_conversation_max_bytes,
    )


async def _forget_memory(settings: Settings, record: SessionRecord, forget: ForgetMemory | None) -> str:
    """The conversation's memory, and its own tool manifest if it had one.
    Returns what there was to say of the memory: forgotten, or none kept — a
    runtime that keeps the memory elsewhere keeps its note of it here."""
    kept = _memory_kept(settings, record)
    forget_session_manifest(manifests_dir(settings.data_dir), record.agent, record.runtime_session_id)
    if forget is not None:
        await forget(record.agent, record.runtime_session_id)
    else:
        forget_conversation_memory(settings.resolved_session_dir, record.agent, record.runtime_session_id)
    return "forgotten" if kept else "none kept"


async def cmd_list(settings: Settings, store: Store, args: argparse.Namespace) -> None:
    records = await store.list(args.agent)
    if not records:
        print("no sessions")
        return
    for r in records:
        print(
            f"{r.agent:<16} {r.kind:<8} {r.conversation_id:<28} "
            f"last_active={r.last_active} memory={'yes' if _memory_kept(settings, r) else 'no'}"
        )


async def cmd_delete(
    settings: Settings, store: Store, args: argparse.Namespace, *, forget: ForgetMemory | None = None,
) -> None:
    """Forget one conversation: its row, its memory (through ``forget`` when
    the application names how its runtimes forget, else the files), the files
    it received, its tasks, and the conversations other agents keep for it."""
    record = await store.delete(args.agent, args.conversation_id)
    if record is None:
        print(f"not found: {args.agent}/{args.conversation_id}")
        return
    # delete() already removed the row; the memory and the files go with it.
    memory = await _forget_memory(settings, record, forget)
    attachments = _attachments(settings)
    files = await attachments.forget(record.agent, record.conversation_id) if attachments is not None else 0
    tasks = await store.delete_tasks(record.agent, conversation_id=record.conversation_id)
    print(
        f"deleted {record.agent}/{record.conversation_id} "
        f"(memory: {memory}, attachments: {files}, scheduled tasks: {tasks})"
    )
    # The conversations other agents keep for this one's tasks go with it too.
    key = per_conversation_key(record.agent, record.conversation_id)
    for asked in [r for r in await store.list() if r.conversation_id == key]:
        if await store.delete(asked.agent, asked.conversation_id) is None:
            continue
        memory = await _forget_memory(settings, asked, forget)
        files = await attachments.forget(asked.agent, asked.conversation_id) if attachments is not None else 0
        print(f"deleted {asked.agent}'s conversation for it (memory: {memory}, attachments: {files})")


async def cmd_purge_idle(
    settings: Settings, store: Store, args: argparse.Namespace, *, forget: ForgetMemory | None = None,
) -> None:
    victims = await purge_idle(
        settings.resolved_session_dir, store, days=args.days, agent=args.agent,
        manifests_dir=manifests_dir(settings.data_dir), attachments=_attachments(settings), forget=forget,
    )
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
             "on mongo (default: DB_NAME, or this library's own)",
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
    asyncio.run(_run(args))


async def _run(args: argparse.Namespace) -> None:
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
        await args.func(settings, store, args)
    finally:
        await store.close()


if __name__ == "__main__":
    main()
