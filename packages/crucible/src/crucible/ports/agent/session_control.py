# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A runtime's session modes and its own commands, handed to a client.

A runtime may keep its session in one of several modes — how much it asks
before it acts — and may offer commands of its own (``/status``, ``/review``)
that a prompt starting with ``/`` runs instead of reaching the model. Both are
the runtime's, and both step around the engine: in a mode where the runtime
stops asking, the engine is not asked either, and a command runs as the
runtime has it. So an agent hands them to a client only when its profile says
so (``AgentSpec.session_control``, off by default); a runtime without them
refuses the setting where its profile is built.

With the setting on, what the runtime offers travels as events of the turn —
the modes, the one in effect, and the commands (``SessionModes``,
``CommandsAvailable``): what the runtime says, never a list of the engine's —
and a client chooses a mode through ``RuntimeControl.set_mode``. None of it
carries a secret: the names and descriptions are the runtime's own.
"""

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from crucible.ports.agent.errors import AgentError

SESSION_MODES = "session_modes"
RUNTIME_COMMANDS = "runtime_commands"

# Why a mode was not set (``ModeRefused.code``), in words a client acts on.
MODE_REFUSED_OFF = "session_control_off"  # the agent's profile does not hand its modes to a client
MODE_REFUSED_UNKNOWN = "unknown_mode"  # the runtime offers no such mode in this session
MODE_REFUSED_NO_SESSION = "no_session"  # no live session of the conversation's: run a turn first
MODE_REFUSED_BY_RUNTIME = "mode_not_set"  # the runtime itself refused the change


def reads_as_command(text: str) -> bool:
    """Whether a runtime would take ``text`` as a command of its own rather
    than a message to the model: a ``/`` first, past the leading whitespace."""
    return text.lstrip().startswith("/")


@dataclass(frozen=True)
class SessionMode:
    """One mode the runtime offers: its id (what ``set_mode`` names), and its
    own name and description of it, for a person choosing."""

    id: str
    name: str = ""
    description: str = ""


@dataclass(frozen=True)
class SessionModes:
    """The modes of the conversation's session as the runtime has them now:
    the one in effect (``current``, a mode's id) and every one it offers.
    Sent when the session opens and whenever either changes; the answer to a
    mode set."""

    current: str
    available: tuple[SessionMode, ...] = ()
    type: str = field(default=SESSION_MODES, init=False)

    def offers(self, mode: str) -> bool:
        return any(offered.id == mode for offered in self.available)


@dataclass(frozen=True)
class RuntimeCommand:
    """A command of the runtime's own: its name (what follows the ``/``),
    what it does, and a hint at what may follow it ("" when nothing)."""

    name: str
    description: str = ""
    input_hint: str = ""


@dataclass(frozen=True)
class CommandsAvailable:
    """The commands the runtime offers in the conversation's session now,
    whole: each update replaces the one before."""

    commands: tuple[RuntimeCommand, ...]
    type: str = field(default=RUNTIME_COMMANDS, init=False)


class ModeRefused(AgentError):
    """A mode was not set: why, as one of the ``MODE_REFUSED_*`` codes, and
    in a sentence."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


@runtime_checkable
class ModeSetter(Protocol):
    """What can put a conversation's runtime session in another of the
    runtime's modes — the flow itself, or the sink in front of it handing
    the word on. ``conversation_id`` is the conversation as the sink keys it.
    Returns the modes as they stand after; raises ``ModeRefused`` (the
    agent's profile hands no mode to a client, the runtime offers no such
    mode, no session of the conversation is live). A program's word, like
    *cancel*: who may say it is the gateway's to decide."""

    async def set_mode(self, conversation_id: str, mode: str) -> SessionModes: ...
