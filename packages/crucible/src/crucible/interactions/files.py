# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ChatFileService: the concrete FileService — resolve the conversation, read the
file, post it as the agent.

It shares the resolution the widget service does (session record -> where to
post, presence -> the agent's own client), which is why it lives beside it.

The path policy is here: an agent may send from its own profile directory (its
working directory), the folder the turn works in when its caller named one
(``TurnScope.cwd``), and its own attachment tree — there, from the directory of the
conversation the call is in (what people sent in it, what the agent wrote for
it) or the tree's own top (what an agent confined per agent writes), never from
another conversation's: one agent talks to many people, and a path is what the
model knows. Nothing from the system temp directory, which every process
shares. A path is resolved before the check, so a symlink cannot lead out of
those roots.
"""

import asyncio
import logging
import mimetypes
from collections.abc import Callable, Mapping
from pathlib import Path

from crucible.interactions.presence import AgentPresence
from crucible.interactions.service import turn_ref
from crucible.ports.chat.files import FileError
from crucible.ports.chat.types import OutgoingFile
from crucible.ports.conversation import ConversationResolver
from crucible.ports.turn import SessionTurns
from crucible.store.base import SessionStore

logger = logging.getLogger(__name__)

# How many files one call may send: enough for "here are the three charts",
# small enough that a confused agent can't flood a conversation.
MAX_FILES_PER_SEND = 5


class ChatFileService:
    def __init__(
        self,
        presence: AgentPresence,
        sessions: SessionStore,
        roots: Mapping[str, tuple[Path, ...]],
        *,
        max_bytes: int,
        turns: SessionTurns | None = None,
        attachments_dir_of: Callable[[str], Path] | None = None,
        conversations: ConversationResolver | None = None,
    ) -> None:
        self._presence = presence
        self._sessions = sessions
        self._roots = roots
        self._max_bytes = max_bytes
        # Where the turn answers, so the file goes there (None: the address).
        self._turns = turns
        # Each agent's attachment tree, and the conversation a call is in:
        # inside the tree, only that conversation's directory (and the tree's
        # top) is the call's to send from. Without ``attachments_dir_of`` the
        # tree is not kept to the conversation; without ``conversations``,
        # only its top is the call's.
        self._attachments_dir_of = attachments_dir_of
        self._conversations = conversations

    async def send(
        self, agent: str, runtime_session_id: str, paths: list[str], *, text: str = "", hop_depth: int = 0
    ) -> list[str]:
        if not paths:
            raise FileError("no file to send")
        if len(paths) > MAX_FILES_PER_SEND:
            raise FileError(f"at most {MAX_FILES_PER_SEND} files at a time")

        record = await self._sessions.get_by_runtime_session(runtime_session_id)
        poster = self._presence.poster(agent, record.last_gateway) if record else None
        if record is None or poster is None:
            logger.warning("send file: no session/poster for %s / %s", agent, runtime_session_id)
            raise FileError("this conversation could not be resolved — no file was sent")

        conversation = await self._conversations(agent, runtime_session_id) if self._conversations is not None else None
        files_dir = conversation.files_dir if conversation is not None else None
        scope = self._turns.current(runtime_session_id) if self._turns is not None else None
        folder = Path(scope.cwd).expanduser().resolve() if scope is not None and scope.cwd else None
        files = [await asyncio.to_thread(self._read, agent, path, files_dir, folder) for path in paths]
        place = self._turns.place(runtime_session_id) if self._turns is not None else None
        await poster.post_files(turn_ref(record, record.last_gateway, place), files, text=text, hop_depth=hop_depth)
        logger.info("agent %s sent %d file(s)", agent, len(files))
        return [file.name for file in files]

    # -- internals ----------------------------------------------------------

    def _read(self, agent: str, path: str, files_dir: Path | None, folder: Path | None) -> OutgoingFile:
        resolved = Path(path).expanduser().resolve()
        in_folder = folder is not None and resolved.is_relative_to(folder)
        if not in_folder and not self._permitted(agent, resolved):
            roots = [*self._roots.get(agent, ()), *([folder] if folder is not None else [])]
            raise FileError(
                f"{path}: outside the directories you may send from ({', '.join(str(r) for r in roots)})"
            )
        if not self._of_this_conversation(agent, resolved, files_dir):
            raise FileError(f"{path}: a file of another conversation's; only this conversation's files can be sent")
        if not resolved.is_file():
            raise FileError(f"{path}: no such file")
        size = resolved.stat().st_size
        if size > self._max_bytes:
            raise FileError(
                f"{resolved.name}: {size} bytes is over the {self._max_bytes}-byte limit"
            )
        mime, _ = mimetypes.guess_type(resolved.name)
        return OutgoingFile(
            name=resolved.name,
            data=resolved.read_bytes(),
            mime=mime or "application/octet-stream",
        )

    def _permitted(self, agent: str, resolved: Path) -> bool:
        roots = self._roots.get(agent, ())
        return any(resolved.is_relative_to(root) for root in roots)

    def _of_this_conversation(self, agent: str, resolved: Path, files_dir: Path | None) -> bool:
        """Whether a file under the agent's attachment tree is this
        conversation's: in its directory, or at the tree's top. A file outside
        the tree is not asked about here."""
        if self._attachments_dir_of is None:
            return True
        tree = self._attachments_dir_of(agent).expanduser().resolve()
        if not resolved.is_relative_to(tree):
            return True
        if resolved.parent == tree:
            return True
        return files_dir is not None and resolved.is_relative_to(files_dir.expanduser().resolve())


def default_roots(profile_dir: Path, attachments_dir: Path | None) -> tuple[Path, ...]:
    """The directories an agent may send files from (resolved, so the membership
    test compares like with like): its profile directory and its attachment
    tree — inside which a call keeps to its own conversation's
    (``ChatFileService``). Not the system temp directory: every process shares
    it, and an agent in a container of its own does not even share this one's.
    """
    roots = [profile_dir, *([attachments_dir] if attachments_dir is not None else [])]
    return tuple(dict.fromkeys(root.expanduser().resolve() for root in roots))
