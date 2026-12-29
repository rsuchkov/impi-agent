# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Where a conversation's memory lives on disk, whichever runtime keeps it.

A runtime remembers a conversation in files of its own; the engine does not
read them, but it decides where they go — a directory per agent and, in it, one
per conversation, so a process allowed to write there reaches no other
conversation's — and it is the engine that deletes them when a conversation is
forgotten. The functions here are the one place that knows the layout: the host
that starts a process, the cleanup command, the retention sweep and the
runtime's own memory checks all ask here.
"""

import contextlib
import hashlib
import logging
import re
from pathlib import Path

from crucible.private_files import private_dir

_DIGEST_CHARS = 12
# What safe_session_id produces: alphanumeric first, then dots, dashes,
# underscores. Only a file whose name carries one is a conversation's memory.
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


logger = logging.getLogger(__name__)

def safe_session_id(raw: str) -> str:
    """Coerce a conversation key into a valid runtime session id
    (``[A-Za-z0-9._-]``, starting and ending alphanumeric).

    The same rule as the store's ``derive_runtime_session_id`` — a digest of the
    original is appended whenever coercion changed it, so two keys that clean to
    the same string still get different sessions. The two copies exist because
    the store may not import the runtimes; ``tests/test_session_store.py`` keeps
    them in agreement."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "-", raw).strip("-._")
    if cleaned == raw:
        return cleaned
    digest = hashlib.sha256(raw.encode()).hexdigest()[:_DIGEST_CHARS]
    return f"{cleaned or 'session'}-{digest}"


def conversation_memory_dir(session_dir: Path, agent: str, session_id: str) -> Path:
    """Where the runtime keeps one conversation's memory: a directory of its
    own, ``<session_dir>/<agent>/<session_id>/``."""
    return session_dir / agent / session_id


def session_files(session_dir: Path, agent: str, session_id: str) -> list[Path]:
    """The files of one conversation's memory, ``<timestamp>_<session_id>.*``
    in its directory."""
    return sorted(conversation_memory_dir(session_dir, agent, session_id).glob(f"*_{session_id}.*"))


def memory_kept(session_dir: Path, agent: str, session_id: str) -> bool:
    """Whether the conversation's directory holds anything — whatever the
    runtime keeps there: its memory itself, or its note of where that is. A
    conversation with nothing there starts over on its next turn, whichever
    runtime it is on."""
    directory = conversation_memory_dir(session_dir, agent, session_id)
    return directory.is_dir() and any(path.is_file() for path in directory.iterdir())


def forget_conversation_memory(session_dir: Path, agent: str, session_id: str) -> int:
    """Delete one conversation's memory, its directory with it: every file in
    it, whichever runtime wrote it — an agent moved from one runtime to the
    other leaves the first one's there. A link is removed, never followed.
    Returns how many files went."""
    directory = conversation_memory_dir(session_dir, agent, session_id)
    if not directory.is_dir() or directory.is_symlink():
        return 0
    removed = 0
    for entry in directory.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            entry.unlink(missing_ok=True)
            removed += 1
    with contextlib.suppress(OSError):  # gone already, or holds a directory not ours to judge
        directory.rmdir()
    return removed


def migrate_session_layout(session_dir: Path) -> int:
    """Move memory kept the earlier way — every conversation's files side by
    side in ``<session_dir>/<agent>/`` — into each conversation's own
    directory. Idempotent: a second run finds nothing to move. Returns how
    many conversations moved."""
    if not session_dir.is_dir():
        return 0
    moved: set[tuple[str, str]] = set()
    for agent_dir in session_dir.iterdir():
        if not agent_dir.is_dir() or agent_dir.is_symlink():
            continue
        for path in agent_dir.iterdir():
            stamp, sep, rest = path.name.partition("_")
            session_id = rest.rsplit(".", 1)[0]
            if not path.is_file() or not (sep and stamp and _SESSION_ID_RE.fullmatch(session_id)):
                continue
            target = private_dir(conversation_memory_dir(session_dir, agent_dir.name, session_id))
            path.rename(target / path.name)
            moved.add((agent_dir.name, session_id))
    return len(moved)


def move_memory_root(former: Path | None, current: Path) -> bool:
    """Move every agent's memory from the directory it was kept in before to
    the one it is kept in now, once: when the former exists and the current
    does not. A rename, so atomic; a second replica finds the move made (or
    nothing to move) and does nothing. Both present means somebody put memory
    in the new place already — the former is left alone and said in the log."""
    if former is None or not former.is_dir():
        return False
    if current.exists():
        logger.warning(
            "conversation memory is read from %s; %s is not read any more — move or remove it",
            current, former,
        )
        return False
    try:
        former.rename(current)
    except FileNotFoundError:  # another replica moved it between the look and the move
        return False
    logger.info("moved conversation memory from %s to %s", former, current)
    return True
