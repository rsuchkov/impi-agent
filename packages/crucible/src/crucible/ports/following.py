# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Following a turn as it runs: the port for a client that reads it whole.

A program on the other end of a gateway — a desktop client, a service — may
follow each of its conversations' turns as they run: the tool activity, the
text as the model writes it, how the turn ended. The flow is handed one
``TurnFollower`` per gateway that has one, by the gateway's name
(``AgentFlow(followers=)``), and asks it as each turn begins.
"""

from typing import Protocol

from crucible.ports.agent.runtime import AgentEvent, Deltas
from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.chat.types import IncomingMessage


class FollowedTurn(Protocol):
    """One turn as the client following it sees it: told every event of the
    turn's — the tool activity, captioned, and the deltas it asked for
    (``deltas``), which go nowhere else — and how the turn ended, once its
    answer and its notices are out."""

    @property
    def deltas(self) -> Deltas: ...

    def on_event(self, event: AgentEvent) -> None: ...

    async def end(self, outcome: TurnOutcome) -> None: ...


class TurnFollower(Protocol):
    """Follows a gateway's conversations turn by turn as they run — for a
    program on the other end that reads the turn whole, the text as it is
    written among it. ``follow`` is asked as each turn begins, with the
    message it answers and the turn's id: None when nobody follows that
    conversation's turns. The flow is handed one per gateway that has one
    (``AgentFlow(followers=)``), by the gateway's name."""

    def follow(self, msg: IncomingMessage, turn_id: str) -> FollowedTurn | None: ...
