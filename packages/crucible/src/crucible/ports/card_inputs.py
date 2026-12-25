"""What an application asks a person to choose on a tool's confirmation card.

A card asks yes or no about the call the model proposed. Some calls want more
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
from crucible.ports.turn import TurnScope

# The field types a card may ask with: a pick from options, a yes or no, and a
# line of text. Workspace pickers and dates need a platform's own widget and
# a resolution the card does not do.
CARD_INPUT_TYPES = frozenset({"select", "radio", "bool", "text", "textarea", "number"})


@dataclass(frozen=True)
class GatedCall:
    """The call a card is about: whose agent, which tool, with what the model
    proposed, in which conversation (``runtime_session_id``), on which
    gateway, in which turn (None between turns)."""

    agent: str
    tool: str
    args: Mapping[str, Any]
    runtime_session_id: str
    gateway: str = ""
    turn: TurnScope | None = None


@dataclass(frozen=True)
class CardForm:
    """A waiting card's fields as a gateway opens them for a person to change:
    the agent the card is for (whose client opens the form) and the fields,
    each holding what is chosen now."""

    agent: str
    form: Form


@dataclass(frozen=True)
class Refuse:
    """The application will not run the call with these answers; ``reason``
    is told the model."""

    reason: str


class CardInputs(Protocol):
    """The application's fields on a confirmation card, and what it makes of
    the answers."""

    async def inputs(self, call: GatedCall) -> Form | None:
        """The fields to ask with on this call's card (``CARD_INPUT_TYPES``),
        each starting at its ``value`` — or None for a card without any."""
        ...

    async def apply(self, call: GatedCall, answers: Mapping[str, str]) -> Mapping[str, Any] | Refuse:
        """The arguments the call runs with, given the person's answers
        (checked against the fields), or a refusal."""
        ...
