# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Getting conversation memory in order before the runtime's first process starts.

What every application that runs a runtime does at startup, in one call:
memory kept where it was kept before the directory was every runtime's moves
to where it is kept now; conversation memory kept before each conversation had
a directory of its own moves into one; conversations idle past ``SESSION_RETENTION_DAYS`` are
forgotten — record, memory and, given the attachment store, the files they
received, together (``session_retention.py``). What a particular runtime needs
of its own files is its driver's (a ``storage`` module beside it), called beside this.

The process's umask is not set here: the application sets it before anything —
a store included — creates a file.
"""

import logging

from crucible.attachments import AttachmentStore
from crucible.config import Settings
from crucible.runtimes.common.memory import migrate_session_layout, move_memory_root
from crucible.session_retention import ForgetMemory, purge_idle
from crucible.store.base import SessionStore
from crucible.tool_manifests import manifests_dir

logger = logging.getLogger(__name__)


async def prepare_runtime_storage(
    settings: Settings, sessions: SessionStore, *, attachments: AttachmentStore | None = None,
    forget: ForgetMemory | None = None,
) -> None:
    """Before anything runs, so nothing live is using what is touched. Every
    step is housekeeping: a failure is said in the log and the application
    carries on serving. ``attachments``: the files a forgotten conversation
    received go with it; ``forget``: how its memory goes, when the runtime is
    the one to ask (``RuntimeControl.reset``) rather than the files."""
    session_dir = settings.resolved_session_dir
    move_memory_root(settings.former_session_dir, session_dir)
    moved = migrate_session_layout(session_dir)
    if moved:
        logger.info("moved %d conversation memories into a directory each", moved)
    if settings.session_retention_days <= 0:
        return
    try:
        forgotten = await purge_idle(
            session_dir, sessions, days=settings.session_retention_days,
            manifests_dir=manifests_dir(settings.data_dir), attachments=attachments, forget=forget,
        )
    except Exception:
        # A store that cannot answer must not keep the application from serving.
        logger.exception("could not forget idle conversations; carrying on")
        return
    if forgotten:
        logger.info("forgot %d conversation(s) idle for %d+ days", len(forgotten),
                    settings.session_retention_days)
