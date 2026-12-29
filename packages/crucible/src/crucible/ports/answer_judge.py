# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the application says of a turn's answer before anyone reads it.

A tool can refuse the model and be called again; until now an answer could
not — the runtime handed back its text and the gateway posted it. An
application that must keep some of what it knows out of some places (a channel
everyone in it reads) says so here, about each answer as it is about to go:
let it go, have the model write it again for the reason given, or put a text
of its own in its place and, if it has one, a text for the person who asked
alone.

``AnswerJudge`` is the application's; the flow asks it of every answer a turn
posts and, while one is set, sends nothing of the answer's text before the
judgement — not as it is written, not to a client following the turn, not when
the turn is stopped.
"""

from dataclasses import dataclass
from typing import Protocol

from crucible.ports.chat.types import ConversationRef

# How many times a turn's answer may be written again before the engine stops
# asking and puts the application's text in its place.
DEFAULT_MAX_REWRITES = 2
# Said where the answer would have gone when the model's last rewrite still
# did not pass, when the judge failed, and when it gave no text of its own.
WITHHELD_TEXT = "I can't post that answer here."


@dataclass(frozen=True)
class AnswerAudience:
    """Who is about to read an answer: the agent's, on a gateway, in a
    conversation (``ref``; ``kind`` one of ``KIND_*``; ``direct`` whether only
    the person and the agent read it — a direct message or a thread in one),
    asked by ``user_id``."""

    agent: str
    gateway: str
    ref: ConversationRef
    kind: str
    direct: bool
    user_id: str


@dataclass(frozen=True)
class Pass:
    """The answer goes as it is."""


@dataclass(frozen=True)
class Revise:
    """The answer does not go; the model writes it again. ``reason`` is told
    the model as the application's, not as anything a person said."""

    reason: str


@dataclass(frozen=True)
class Withhold:
    """The answer does not go: ``text`` goes in its place, and ``private``,
    when there is any, to the person who asked alone — where the gateway can
    reach one person inside a conversation; where it cannot, ``private`` is
    not sent."""

    text: str
    private: str = ""


Judgement = Pass | Revise | Withhold


class AnswerJudge(Protocol):
    """Judge an answer before it is posted. ``rewrite`` says which writing of
    it this is: 0 for the first, 1 for the first rewrite, and so on. An
    exception, or anything but a ``Judgement``, holds the answer back."""

    async def judge(self, audience: AnswerAudience, text: str, rewrite: int) -> Judgement: ...
