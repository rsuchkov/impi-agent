# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What an application asks a person to choose on a tool's confirmation card.

A card asks yes or no about a call — the model's, as the application's call
policies left it (``ports.tool_policy``). Some calls want more
from the person than that: which access profile a new listener runs with,
which environment a deploy goes to — a choice the model must not make, since
in a channel the model reads what strangers wrote. The application adds the
fields here (``inputs``: a ``Form``), the card shows what is chosen and lets
the person change it, and before the call runs the application applies the
answers to it (``apply``): new arguments, or a refusal.

The model never fills a field: an answer comes from the person, or is the
value the application started the field with. The engine checks each answer
against the field (an option of a select, a word of a bool) before the
application sees it. A window ("allow for a while") keeps the person's
answers: a call under it is applied with them, when they are still among the
call's own options, and asked about afresh when not.

Only the cards of the engine's tools have fields: a runtime's built-in tool
is called by the runtime, with arguments nobody can change on the way.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from crucible.ports.chat.types import Form
from crucible.ports.tool_policy import Refuse, ToolCall

# The field types a card may ask with: a pick from options, a yes or no, and a
# line of text. Workspace pickers and dates need a platform's own widget and
# a resolution the card does not do.
CARD_INPUT_TYPES = frozenset({"select", "radio", "bool", "text", "textarea", "number"})


@dataclass(frozen=True)
class CardForm:
    """A waiting card's fields as a gateway opens them for a person to change:
    the agent the card is for (whose client opens the form) and the fields,
    each holding what is chosen now."""

    agent: str
    form: Form


class CardInputs(Protocol):
    """The application's fields on a confirmation card, and what it makes of
    the answers."""

    async def inputs(self, call: ToolCall) -> Form | None:
        """The fields to ask with on this call's card (``CARD_INPUT_TYPES``),
        each starting at its ``value`` — or None for a card without any."""
        ...

    async def apply(self, call: ToolCall, answers: Mapping[str, str]) -> Mapping[str, Any] | Refuse:
        """The arguments the call runs with, given the person's answers
        (checked against the fields), or a refusal."""
        ...
