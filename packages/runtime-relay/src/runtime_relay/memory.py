"""What this host keeps of its agent's conversations: each one's memory, in a
directory of its own under the session directory (``spawn.conversation_memory_dir``).

The engine holds the inventory of conversations and this side holds their
memory, so the engine asks: which conversations are remembered here, and —
when one is deleted, reset or idle past the retention — forget it. Nothing
here decides that a conversation is over.
"""

import contextlib
from pathlib import Path

from runtime_relay.spawn import SESSION_ID_RE, conversation_memory_dir


def kept_sessions(session_root: Path) -> list[str]:
    """The conversations this host keeps memory of: a directory under the
    session id with a file in it. A link is not a conversation's directory."""
    if not session_root.is_dir():
        return []
    return sorted(
        entry.name
        for entry in session_root.iterdir()
        if SESSION_ID_RE.fullmatch(entry.name)
        and entry.is_dir()
        and not entry.is_symlink()
        and any(path.is_file() for path in entry.iterdir())
    )


def forget(session_root: Path, session_id: str) -> int:
    """Delete one conversation's memory, its directory with it: every file in
    it, and a link removed rather than followed — the process that wrote the
    directory may have left one. Returns how many files went."""
    directory = conversation_memory_dir(session_root, session_id)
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
