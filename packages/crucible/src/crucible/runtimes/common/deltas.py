# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""DeltaStretches: a turn's text and reasoning as they are written.

A turn that asked for deltas (``Deltas``) is told each piece of the model's
text, and of its reasoning, as it comes — each under the id of the stretch it
belongs to: one id from the first piece until the stretch ends (a tool call, a
new message of the model's, a message read into the turn), a new one after.
What the turn did not ask for is never made.
"""

import uuid

from crucible.ports.agent.events import TextDelta, ThoughtDelta
from crucible.ports.agent.runtime import NO_DELTAS, Deltas


class DeltaStretches:
    def __init__(self, asked: Deltas = NO_DELTAS) -> None:
        self.asked = asked
        # The ids of the stretches being written: "" until one begins.
        self._text = ""
        self._thought = ""

    def text(self, piece: str) -> TextDelta | None:
        """The delta for a piece of text; None when the turn asked for none
        or the piece is empty."""
        if not self.asked.text or not piece:
            return None
        self._text = self._text or uuid.uuid4().hex
        return TextDelta(self._text, piece)

    def thought(self, piece: str) -> ThoughtDelta | None:
        """The delta for a piece of reasoning; None when the turn asked for
        none or the piece is empty."""
        if not self.asked.thoughts or not piece:
            return None
        self._thought = self._thought or uuid.uuid4().hex
        return ThoughtDelta(self._thought, piece)

    def end(self) -> None:
        """What is written next is a new stretch of text and of reasoning."""
        self._text = ""
        self._thought = ""
