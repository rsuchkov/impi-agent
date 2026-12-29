# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Asking a person before a call runs: how asking ended, and the port a runtime
asks through about one of its own built-in tools.

A typed tool of the engine's declares that it must be confirmed, and the tool
server asks before it runs it. A built-in tool of the runtime's — its shell,
its file edits — runs inside the runtime's process, where the engine has no
door to stand at; what the engine has instead is the runtime's own question
("may this run?") or a hook of its tool extension. A profile names the
built-ins that must be confirmed (``AgentSpec.builtins_to_confirm``), and the runtime
asks this port about each call of one: the same card, the same people, the
same windows as a typed tool's — the composition puts the engine's gate
behind it — and only ``ALLOWED`` lets the call run.

The runtime says what the call is in its own terms turned neutral
(``BuiltinCall``): the files it changes and how, the command it runs. What a
person is shown is drawn from that on the other side of the port.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Protocol


class ConfirmOutcome(Enum):
    """How asking ended. Only ALLOWED runs the call; the refusals are kept
    apart because the model is told which one it was — a person's no, a
    person's absence and a turn nobody waits in call for different next steps."""

    ALLOWED = auto()
    DENIED = auto()  # a person said no
    UNANSWERED = auto()  # nobody answered before the question expired
    NO_APPROVER = auto()  # nowhere to ask, or the question could not be posted
    NOBODY_WAITS = auto()  # nobody waits in this turn, so nobody was asked


@dataclass(frozen=True)
class FileChange:
    """One change a call would make to a file: ``old`` replaced by ``new`` in
    ``path`` — at every place ``old`` occurs when ``every_occurrence``, else
    at one. ``old`` None: the file is written whole — made, or overwritten
    with ``new``."""

    path: str
    old: str | None
    new: str
    every_occurrence: bool = False


@dataclass(frozen=True)
class BuiltinCall:
    """A call of one of the runtime's built-in tools, as the runtime tells it:
    ``tool`` by the name the runtime reports its calls by (what ``ToolStarted``
    says), the arguments the model wrote, the kind of call (``TOOL_KIND_*`` of
    ``ports.agent.events``, "" when not said), the runtime's own one-line
    title of it ("" when it gives none), the files it names, the changes it
    would make to them, and the command it would run ("" when it runs none).
    The files may name more than the changes do: a runtime need not show
    every change — one too large, the source of a move — and a file named
    with no change shown is still one the call may change."""

    tool: str
    args: Mapping[str, Any] = field(default_factory=dict)
    kind: str = ""
    title: str = ""
    locations: tuple[str, ...] = ()
    changes: tuple[FileChange, ...] = ()
    command: str = ""


class BuiltinConfirmation(Protocol):
    """Ask a person whether a built-in call may run, in the conversation the
    runtime session id names. MUST always resolve: a person who never answers
    is ``UNANSWERED``, nobody to ask ``NO_APPROVER``. Cancelled (the turn was
    stopped while the question was up), the question is withdrawn and the
    cancellation goes on."""

    async def confirm(self, agent: str, call: BuiltinCall, *, runtime_session_id: str) -> ConfirmOutcome: ...
