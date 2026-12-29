# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Notices a conversation is owed: said while no turn of it ran.

On a gateway nobody reads between turns — a program that calls a tool and
reads the answer (http, mcp) — a notice said after the turn ended would reach
nobody: a task called off once the turn that asked was over, say. The gateway
keeps it for whoever comes back: the next turn's journal opens with it, and a
client that asks the conversation sees it pending. The port is what the
gateway writes and reads; the store implements it, so every replica of the
gateway owes the same notices, whichever one said them.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class OwedNotice:
    """One such notice. ``conversation`` is the gateway's own key; ``owner`` is
    the caller the conversation's last turn ran for (realm/user) — the one the
    notice is shown to, "" when the gateway never ran a turn there (shown to
    whoever comes back); ``owed_at`` is ISO, for the retention."""

    conversation: str
    owner: str
    code: str
    text: str
    owed_at: str


class OwedNotices(Protocol):
    async def owe_notice(self, record: OwedNotice) -> None: ...

    async def owed_notices(self, conversation: str, owner: str) -> list[OwedNotice]:
        """What the conversation owes ``owner`` — theirs and nobody's — oldest first."""
        ...

    async def settle_notices(self, conversation: str, owner: str) -> None:
        """The notices ``owed_notices`` would answer were told: forget them."""
        ...

    async def drop_notices_before(self, owed_at: str) -> int:
        """Forget notices older than the moment nobody came back for; how many."""
        ...
