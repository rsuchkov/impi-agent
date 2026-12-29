# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The directory a client names for a turn's process to work in.

A client that runs beside the engine on one machine — a desktop program with
the person's projects in folders — names the folder a conversation's agent is
to work in. The operator says which folders a client may name: its roots. A
client with none may name no folder; one with roots may name an existing
directory inside one of them, symlinks resolved first, so a link cannot lead
out of them. A conversation keeps the folder its last message named for the
messages that name none (``ConversationFolders``).
"""

from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path

# Why a named folder was refused: what the client acts on.
CWD_NOT_ALLOWED = "cwd_not_allowed"  # this client may name no folder
CWD_REFUSED = "cwd_refused"  # not an existing directory inside one of its roots
# How many conversations' folders are remembered; past it the least recently
# named is forgotten, and its next message works in the agent's own folder.
FOLDERS_REMEMBERED = 10_000


class WorkingDirRefused(Exception):
    """The folder was not taken: ``code`` (``CWD_*``) and a sentence."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def working_dir_within(cwd: str, roots: Sequence[str]) -> str:
    """``cwd`` resolved, when it is an existing directory inside one of
    ``roots`` (each resolved too); raises ``WorkingDirRefused`` otherwise."""
    if not roots:
        raise WorkingDirRefused(CWD_NOT_ALLOWED, "this client may not name a working folder (it has no roots)")
    if not Path(cwd).is_absolute():
        # Relative to what? The engine's own directory is no client's business.
        raise WorkingDirRefused(CWD_REFUSED, f"the working folder {cwd!r} is not an absolute path")
    try:
        resolved = Path(cwd).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise WorkingDirRefused(CWD_REFUSED, f"the working folder {cwd!r} does not exist") from exc
    if not resolved.is_dir():
        raise WorkingDirRefused(CWD_REFUSED, f"the working folder {cwd!r} is not a directory")
    for root in roots:
        try:
            within = resolved.is_relative_to(Path(root).resolve())
        except (OSError, RuntimeError):
            continue
        if within:
            return str(resolved)
    raise WorkingDirRefused(CWD_REFUSED, f"the working folder {cwd!r} is not inside any of this client's roots")


class ConversationFolders:
    """The folder each conversation's turns work in, as its messages named it.
    In memory: a restart forgets them all, and so does another replica."""

    def __init__(self, remembered: int = FOLDERS_REMEMBERED) -> None:
        self._remembered = remembered
        # (agent, conversation) -> the folder its last message named.
        self._folders: OrderedDict[tuple[str, str], str] = OrderedDict()

    def folder(self, agent: str, conversation: str, cwd: str | None, roots: Sequence[str]) -> str:
        """The folder a message's turn works in: ``cwd`` within ``roots``,
        remembered for the conversation — or, with none named, the one its
        last message named, checked against ``roots`` again; "" for the
        agent's own. Raises ``WorkingDirRefused``."""
        key = (agent, conversation)
        if cwd is None:
            remembered = self._folders.get(key, "")
            return working_dir_within(remembered, roots) if remembered else ""
        folder = working_dir_within(cwd, roots)
        self._folders[key] = folder
        self._folders.move_to_end(key)
        while len(self._folders) > self._remembered:
            self._folders.popitem(last=False)
        return folder
