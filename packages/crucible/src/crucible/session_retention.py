# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Forgetting conversations by age: the record, the runtime's memory of it and
the files it received.

All of it in one motion — deleting only one part silently resets or orphans a
conversation. The one place this is done: the sessions command and an
application that purges at startup both call it. Where a conversation's memory
lives is ``runtimes.common.memory``'s to say.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from crucible.attachments import AttachmentStore
from crucible.runtimes.common.memory import forget_conversation_memory
from crucible.store.base import SessionRecord, SessionStore, idle_before
from crucible.tool_manifests import forget_session_manifest

logger = logging.getLogger(__name__)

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
    forgotten; a conversation whose memory could not be (``forget`` raised)
    keeps its record, and the next purge tries again — as do the agent's
    other conversations, which this purge does not ask after (a runtime that
    did not answer for one would make each of them wait as long)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    forgotten: list[SessionRecord] = []
    unanswered: set[str] = set()  # agents whose memory could not be forgotten this purge
    for record in [r for r in await store.list(agent) if idle_before(r, cutoff)]:
        if record.agent in unanswered:
            continue
        # The memory first: one that cannot be forgotten now (kept where the
        # runtime cannot be reached) keeps its record, and the next purge
        # tries again — a record deleted before would leave it nobody's.
        try:
            if forget is not None:
                await forget(record.agent, record.runtime_session_id)
            else:
                forget_conversation_memory(session_dir, record.agent, record.runtime_session_id)
        except Exception as exc:  # noqa: BLE001 - one agent's memory must not stop the rest
            unanswered.add(record.agent)
            logger.warning(
                "conversations of %s are kept: the memory of %s could not be forgotten (%s); "
                "the next purge tries again",
                record.agent, record.conversation_id, exc,
            )
            continue
        await store.delete(record.agent, record.conversation_id)
        if manifests_dir is not None:
            forget_session_manifest(manifests_dir, record.agent, record.runtime_session_id)
        if attachments is not None:
            await attachments.forget(record.agent, record.conversation_id)
        forgotten.append(record)
    return forgotten

