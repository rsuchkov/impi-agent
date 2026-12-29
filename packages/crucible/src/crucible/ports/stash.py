# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Where a conversation keeps a value too large to hand the model whole.

A tool that computes something big — a program's result over a thousand
records — puts it here and names it to the model by id; a later call in the
same conversation takes it back by that id. What is stashed is JSON text and
whether any of it is text other people wrote, so taking it back keeps that
mark. A conversation's stash is its own: an id from another conversation is
not found. It lives as long as the conversation's files do and is forgotten
with them; the oldest entries make room for new ones.
"""

from dataclasses import dataclass
from typing import Protocol


class StashError(Exception):
    """A stash the call cannot use: an id that is not there (never was, another
    conversation's, or made room for), or a value over the stash's size."""


@dataclass(frozen=True)
class Stashed:
    """One value as it was put: its id, the JSON text, and whether it holds
    text other people wrote."""

    stash_id: str
    text: str
    untrusted: bool


class Stash(Protocol):
    """A conversation's stash."""

    async def put(self, text: str, *, untrusted: bool) -> str:
        """Keep ``text`` (JSON) and return its id. ``StashError`` when it is
        larger than one entry may be."""
        ...

    async def get(self, stash_id: str) -> Stashed:
        """The value under ``stash_id``; ``StashError`` when there is none."""
        ...
