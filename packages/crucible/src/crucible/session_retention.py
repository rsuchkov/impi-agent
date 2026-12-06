"""Forgetting conversations by age: the record, the runtime's memory of it and
the files it received.

All of it in one motion — deleting only one part silently resets or orphans a
conversation. The one place this is done: the sessions command and an
application that purges at startup both call it. Where a conversation's memory
lives is ``runtimes.common.memory``'s to say.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from crucible.attachments import AttachmentStore
from crucible.runtimes.common.memory import forget_conversation_memory
from crucible.store.base import SessionRecord, SessionStore, idle_before
from crucible.tool_manifests import forget_session_manifest

# How a conversation's memory is forgotten: given the agent and the runtime
# session id, the runtime does what its memory needs (a file deleted, a
# session deleted on a server) — ``RuntimeControl.reset`` is one.
ForgetMemory = Callable[[str, str], Awaitable[None]]


async def purge_idle(
    session_dir: Path, store: SessionStore, *, days: int, agent: str | None = None,
    manifests_dir: Path | None = None, attachments: AttachmentStore | None = None,
    forget: ForgetMemory | None = None,
) -> list[SessionRecord]:
    """Forget every conversation idle for ``days`` or more: the record, the
    runtime's memory — through ``forget`` when the application gives one (a
    runtime that keeps a conversation elsewhere than in files under
    ``session_dir``), else the files — given ``manifests_dir`` the tool
    manifest a conversation entitled to less than its agent had of its own,
    and given ``attachments`` the files it received. Returns what was
    forgotten."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    victims = [r for r in await store.list(agent) if idle_before(r, cutoff)]
    for record in victims:
        await store.delete(record.agent, record.conversation_id)
        if forget is not None:
            await forget(record.agent, record.runtime_session_id)
        else:
            forget_conversation_memory(session_dir, record.agent, record.runtime_session_id)
        if manifests_dir is not None:
            forget_session_manifest(manifests_dir, record.agent, record.runtime_session_id)
        if attachments is not None:
            await attachments.forget(record.agent, record.conversation_id)
    return victims

