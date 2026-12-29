# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A driver's notes of conversations' sessions kept in its own process
(``ports.agent.session_notes``): what a driver uses when the application gives
it no store to keep them in. A later process of a conversation in this one —
after an idle one was reaped, or a reload — resumes it and is put back in its
mode; a restart of the engine forgets both.
"""

import dataclasses
from datetime import datetime, timezone

from crucible.ports.agent.session_notes import SessionNote


class InMemorySessionNotes:
    """``SessionNotes`` in a dict, for the life of the process."""

    def __init__(self) -> None:
        self._notes: dict[tuple[str, str], SessionNote] = {}

    async def session_note(self, agent: str, runtime_session_id: str) -> SessionNote | None:
        return self._notes.get((agent, runtime_session_id))

    async def note_resume_id(self, agent: str, runtime_session_id: str, resume_id: str) -> None:
        noted = self._notes.get((agent, runtime_session_id), SessionNote())
        self._notes[(agent, runtime_session_id)] = dataclasses.replace(
            noted, resume_id=resume_id, resume_noted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    async def note_session_mode(self, agent: str, runtime_session_id: str, mode: str) -> None:
        noted = self._notes.get((agent, runtime_session_id), SessionNote())
        self._notes[(agent, runtime_session_id)] = dataclasses.replace(noted, session_mode=mode)

    async def forget_session_note(self, agent: str, runtime_session_id: str) -> None:
        self._notes.pop((agent, runtime_session_id), None)
