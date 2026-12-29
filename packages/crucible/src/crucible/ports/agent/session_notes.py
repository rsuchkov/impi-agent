# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a runtime driver notes of a conversation's session for a later
process: the id the runtime keeps the session under, and the mode a client
chose for it.

A runtime that keeps a conversation's transcript itself (in its own home)
resumes it by an id of its own, which the engine has to remember between
processes; a runtime with session modes (``ports.agent.session_control``)
is put back in the mode a client chose. Both decide what a later process of
the conversation does — which transcript it goes on from, what it may do
unasked — so neither is kept where the runtime's process can write: the
driver reaches them through this port, which the application composes over
its store, beside the conversation's record. A driver given none keeps them
in its own process.

The key is the conversation's runtime session id (the one a driver is
handed, ``<agent>--<conversation>``), with its agent.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SessionNote:
    """A conversation's note: the id the runtime resumes its session by ("" when
    none is noted), the session mode a client last chose for it ("" when none
    was), and when the id was last noted (ISO 8601 UTC, after every turn)."""

    resume_id: str = ""
    session_mode: str = ""
    resume_noted_at: str = ""


class SessionNotes(Protocol):
    """Where a driver keeps its notes of conversations' sessions. The id and the
    mode are written apart — a turn notes the id, a client's choice the mode —
    so neither writer puts back the other's field from an older copy."""

    async def session_note(self, agent: str, runtime_session_id: str) -> SessionNote | None:
        """The conversation's note; None when nothing is noted of it."""
        ...

    async def note_resume_id(self, agent: str, runtime_session_id: str, resume_id: str) -> None:
        """Note the id the runtime resumes the conversation's session by, and
        that it was noted now; the mode is kept."""
        ...

    async def note_session_mode(self, agent: str, runtime_session_id: str, mode: str) -> None:
        """Note the mode a client chose for the conversation's session; the id
        is kept."""
        ...

    async def forget_session_note(self, agent: str, runtime_session_id: str) -> None:
        """Forget the conversation's note, id and mode both."""
        ...
