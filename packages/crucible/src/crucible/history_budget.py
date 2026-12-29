# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""How much of a conversation's history goes into a prompt: one message cut
past a limit, and the newest messages that fit a budget.

Shared by the flow's history and the conversation handed to a trusted agent
with a task. The newest messages carry the most context, so the walk runs
from the newest back: each message whole up to its own limit; the first one
that does not fit what is left is cut to fit it — when enough of it can stay
to be worth reading — and everything older is left out. A cut message says
so at its end, in a mark the caller words (the flow names the tool that reads
the rest where the agent has it).
"""

from collections.abc import Callable, Sequence
from typing import TypeVar

# What a message is cut with when nothing reads the rest.
CUT_MARK = "[… {left} more characters not shown]"
# The least of a message worth keeping when it is cut to fit what is left of
# the budget; with less room than this, the walk stops before it.
CUT_MIN_CHARS = 200

Item = TypeVar("Item")


def cut_message(text: str, limit: int, mark: Callable[[int], str] | None = None) -> str:
    """``text`` whole up to ``limit`` characters; past it, cut — the blank at
    the cut dropped — and ended with ``mark(left)``, ``left`` being every
    character not shown (``CUT_MARK`` by default). The mark goes on the last
    kept line after a space, so a quoting that escapes a ``[`` at a line's
    start leaves it as written."""
    if len(text) <= limit:
        return text
    kept = text[:limit].rstrip()
    left = len(text) - len(kept)
    said = mark(left) if mark is not None else CUT_MARK.format(left=left)
    return f"{kept} {said}" if kept else said


def fit_newest(
    items: Sequence[Item], line: Callable[[Item, int], str], *, budget: int, item_max: int,
) -> list[str]:
    """The lines of the newest ``items`` that fit ``budget`` characters (each
    line and its newline), oldest first. ``line(item, limit)`` renders an
    item with at most ``limit`` characters of its text (``cut_message``).
    Each item gets ``item_max``; the newest one that then does not fit is cut
    to what is left, if at least ``CUT_MIN_CHARS`` of it can stay, and no
    older one is kept."""
    kept: list[str] = []
    room = budget
    for item in reversed(items):
        whole = line(item, item_max)
        if len(whole) + 1 <= room:
            kept.append(whole)
            room -= len(whole) + 1
            continue
        # Cut to what is left: the rendering around the text (a speaker, an
        # escape, the mark) is measured, not guessed, by rendering again.
        limit = min(item_max, room - 1)
        while limit >= CUT_MIN_CHARS:
            cut = line(item, limit)
            over = len(cut) + 1 - room
            if over <= 0:
                kept.append(cut)
                break
            limit -= over
        break
    return kept[::-1]
