# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a consumer of the approval primitive exposes to the layer that calls it.

Declared here, with no dependencies of its own, so the tool layer can require an
approval without importing the store or the chat clients that producing one
needs.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from crucible.ports.agent.confirmation import ConfirmOutcome
from crucible.ports.chat.types import CallPreview
from crucible.ports.tool_policy import Refuse


@dataclass(frozen=True)
class NotAsked:
    """The gate did not put the question to anyone, for a reason of its own —
    a budget of questions spent for this turn, a policy that refuses the call
    outright — and says the reason, which the model hears as
    ``not asked: <reason>``. The one outcome with words of the gate's in it,
    because the three ``ConfirmOutcome`` refusals are facts about a person
    and this one is a fact about the gate."""

    reason: str


@dataclass(frozen=True)
class AllowedWith:
    """A yes, with the arguments the call runs with: the person answered the
    card's fields and the application applied the answers
    (``ports.card_inputs``). ``ALLOWED`` is a yes with the model's own."""

    args: Mapping[str, Any]


class ToolApproving(Protocol):
    """Ask a human whether a tool call may go ahead.

    The tool server holds one of these and consults it before executing a tool
    that declares ``requires_confirmation``. Anything but a yes (``ALLOWED`` or
    ``AllowedWith``) means the call does not happen, and says why: a refusal, a silence, nobody available
    to ask — or ``NotAsked``, when the gate never asked and says why. A yes
    is ``ALLOWED``, or ``AllowedWith`` the arguments to run with instead of
    the model's; ``Refuse`` is the application's no to the answers a person
    gave on the card's fields. ``preview``
    is what the tool itself says the call would do (``Tool.describe``), for the
    card; None means the person is shown the arguments. ``display_name`` is the
    tool's name for a person (``Tool.display_name``), "" when it declares none.
    """

    async def confirm(
        self,
        agent: str,
        tool: str,
        args: dict[str, Any],
        *,
        runtime_session_id: str,
        preview: CallPreview | None = None,
        display_name: str = "",
        grantable: bool = True,
    ) -> ConfirmOutcome | NotAsked | AllowedWith | Refuse: ...
