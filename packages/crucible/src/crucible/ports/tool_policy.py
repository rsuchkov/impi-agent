# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What an application says of a call of a tool, before it runs and after.

A tool's call reaches the engine's tool runner whichever way it was made — the
model's own call, a call a program made (``run_python``), a call in a turn
another agent handed a task to, an MCP server's tool through the engine — so
a rule kept here holds on every one of those paths, and for a tool added
later without a second edit: scoping a tracker's query to the projects a
person may see, refusing an argument, auditing every call, cutting from a
result what the person may not read.

A policy says, before the call, ``Pass``, ``Refuse(reason)`` (the model reads
the reason as the tool's refusal; nothing runs) or ``Rewrite(args, note)`` (the
call runs with ``args``; ``note``, when given, is told the model beside the
result, so it knows its call was changed — also when the call then fails, and
on a call a program made, with the program's answer). After the call it says
``Pass``, ``Refuse(reason)`` or ``Replace(result)``. A refusal after the call
does not undo what the call did — it keeps the result from the model: ``after``
is for what a call reads. ``after`` sees a result only: a call that fails
reaches the model with the tool's own error. Policies run in order, each seeing what the one before it
made of the call; the first refusal ends it. A policy that raises refuses.

Before comes first: a card that asks a person about the call shows the
arguments as a policy rewrote them. The answers to a card's fields
(``ports.card_inputs``) are the application's own and are not judged again.

What a policy does not see: a runtime's built-in tools (its shell, its file
edits run inside the runtime) and an MCP server the runtime reaches itself
rather than through the engine.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from crucible.ports.conversation import SessionConversation
from crucible.ports.turn import TurnScope


@dataclass(frozen=True)
class ToolCall:
    """A call as a policy judges it: whose agent, which tool, with what, in
    which conversation (``runtime_session_id``, and what the engine knows of
    it — None when it knows nothing), on which gateway, in which turn (None
    between turns; its attributes are what the application put on it), and
    whether a program made it (``run_python``) rather than the model."""

    agent: str
    tool: str
    args: Mapping[str, Any]
    runtime_session_id: str
    gateway: str = ""
    turn: TurnScope | None = None
    conversation: SessionConversation | None = None
    from_program: bool = False


@dataclass(frozen=True)
class Pass:
    """The call, or its result, goes on as it is."""


@dataclass(frozen=True)
class Refuse:
    """The application's no, with the ``reason`` the model reads — to a call
    (``ToolCallPolicy``) or to what a person chose on a card's fields
    (``ports.card_inputs``)."""

    reason: str


@dataclass(frozen=True)
class Rewrite:
    """The call runs with ``args`` instead; ``note``, when given, is told the
    model beside the result."""

    args: Mapping[str, Any]
    note: str = ""


@dataclass(frozen=True)
class Replace:
    """The model reads ``result`` instead of what the call returned."""

    result: Any


class ToolCallPolicy(Protocol):
    """An application's rule over the calls of the engine's tools."""

    async def before(self, call: ToolCall) -> Pass | Refuse | Rewrite: ...

    async def after(self, call: ToolCall, result: Any) -> Pass | Refuse | Replace: ...
