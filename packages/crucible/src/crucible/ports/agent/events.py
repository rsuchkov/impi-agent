# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Runtime events a flow can read without knowing the runtime.

A runtime streams what it is doing through ``on_event``. Most of that stream is
the runtime's own vocabulary and crosses the port as-is, promising nothing
beyond a ``type``. The events here are different: what tool ran, with what, and
how it ended, and what the model said on its way to the next call, are things
a flow acts on — they are what a person watching the turn is shown — so they
cross in a shape every runtime has to fill the same way.

Arguments travel; results deliberately do not. A result is the one place a
value the agent was granted could surface, and nothing built on these events is
allowed to see it — with one exception, asked for by name: the output of the
runtime's own built-in tools (``ToolOutput``), sent only when the turn asked
for it (``Deltas.tool_output``) and only to the one who asked, like a delta.
Never the result of a typed tool of the engine's.

What kind of call a tool made (``ToolStarted.kind``: it read, it edited, it
ran a command), the runtime's own title for it and the files it names are
not results but what the call is about, and travel with the arguments. So
does the model's plan (``PlanUpdated``), where the runtime keeps one.

The text as the model writes it (``TextDelta``) and its reasoning as it thinks
(``ThoughtDelta``) cross only when the turn asked for them
(``ports.agent.runtime.Deltas``): a runtime the turn asked nothing of sends
neither. A delta is for the one who asked — a person watching the answer
being written — and goes nowhere else: not into a chat, a journal, a trace or
the telemetry. A progress remark is text the model wrote for the person; a
thought is not, which is why it crosses only on that ask.
"""

from dataclasses import dataclass, field
from typing import Any

from crucible.ports.agent.runtime import TokenUsage

TOOL_STARTED = "tool_started"
TOOL_FINISHED = "tool_finished"
TEXT_PROGRESS = "text_progress"
CALL_AWAITING = "call_awaiting"
MODEL_CALL_ENDED = "model_call_ended"
MESSAGE_READ = "message_read"
ANSWERED = "answered"
TEXT_DELTA = "text_delta"
THOUGHT_DELTA = "thought_delta"
PLAN_UPDATED = "plan_updated"
TOOL_OUTPUT = "tool_output"

# What kind of call a built-in tool made, in words of the port's own (a runtime
# maps its tools, or its own kinds, onto them; "" when it cannot say).
TOOL_KIND_READ = "read"
TOOL_KIND_EDIT = "edit"
TOOL_KIND_DELETE = "delete"
TOOL_KIND_MOVE = "move"
TOOL_KIND_SEARCH = "search"
TOOL_KIND_EXECUTE = "execute"
TOOL_KIND_FETCH = "fetch"
TOOL_KIND_OTHER = "other"
TOOL_KINDS = (
    TOOL_KIND_READ, TOOL_KIND_EDIT, TOOL_KIND_DELETE, TOOL_KIND_MOVE, TOOL_KIND_SEARCH, TOOL_KIND_EXECUTE,
    TOOL_KIND_FETCH, TOOL_KIND_OTHER,
)

# What form a piece of a built-in tool's output takes (``ToolOutput.form``): text it
# returned, a change to a file, or what a command printed.
OUTPUT_TEXT = "text"
OUTPUT_DIFF = "diff"
OUTPUT_TERMINAL = "terminal"


@dataclass(frozen=True)
class ToolStarted:
    """A tool call has begun. ``call_id`` pairs it with its ``ToolFinished``.

    ``caption`` is a short line for a person watching — "Reading PROJ-123" —
    written by whoever knows the tool (see ``ports.agent.captions``), never by
    the model and never the arguments themselves: an argument is a whole script
    or a whole comment as often as it is a key. A runtime leaves it empty.

    For a built-in tool of the runtime's, the runtime says what kind of call it
    is (``kind``, one of ``TOOL_KINDS``), its own one-line ``title`` of it
    when it has one, and the files the call names (``locations``) — for a
    client that shows a call by what it does to which file. A typed tool of
    the engine's leaves the three empty: its caption says what it does."""

    call_id: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    caption: str = ""
    kind: str = ""
    title: str = ""
    locations: tuple[str, ...] = ()
    type: str = field(default=TOOL_STARTED, init=False)


@dataclass(frozen=True)
class ToolFinished:
    """The call ended. ``duration_s`` is measured by the runtime driver between
    the two events, since not every runtime reports its own timing."""

    call_id: str
    tool: str
    is_error: bool = False
    duration_s: float = 0.0
    type: str = field(default=TOOL_FINISHED, init=False)


@dataclass(frozen=True)
class TextProgress:
    """Text the model wrote and then went on to call tools: a remark on the way
    ("Found the workflow, now listing transitions"), not the answer. The answer
    is what the model says after its last call, and travels in the result."""

    text: str
    type: str = field(default=TEXT_PROGRESS, init=False)


@dataclass(frozen=True)
class ModelCallEnded:
    """The model answered once: one request to it and its reply, the unit a
    turn is made of — several when the model calls tools between. What that
    one answer cost (``usage``, when the runtime reports it per answer; None
    otherwise), which model gave it (``provider/model``, "" when not said),
    how it stopped, and how long it took, measured by the driver. ``index``
    counts the answers of the turn from 0. The answer's text does not travel:
    the reply is in the result, a remark in ``TextProgress``."""

    index: int
    model: str = ""
    usage: TokenUsage | None = None
    stop_reason: str = ""
    duration_s: float = 0.0
    type: str = field(default=MODEL_CALL_ENDED, init=False)


@dataclass(frozen=True)
class MessageRead:
    """The model read a message put to the turn while it ran (a person joining
    it): the text as it was put, so whoever put it knows which one. From here
    on the turn answers that message too."""

    text: str
    type: str = field(default=MESSAGE_READ, init=False)


@dataclass(frozen=True)
class Answered:
    """What the model had written when it read a message put to the turn, with
    no tool call after it: its answer to what came before, finished — not a
    remark on the way. It travels because it is for the person, and the turn
    goes on to answer what joined. The turn's result is the answer to that."""

    text: str
    type: str = field(default=ANSWERED, init=False)


@dataclass(frozen=True)
class CallAwaiting:
    """The engine, not the runtime: a call of ``tool`` has been put to the
    person — a confirmation card is up — and the turn waits on their answer.
    What a person watching should read as "waiting for you", not as a tool
    that is slow. Over when that call's ``ToolFinished`` comes: allowed and
    run, or refused (``is_error``)."""

    tool: str
    type: str = field(default=CALL_AWAITING, init=False)


@dataclass(frozen=True)
class TextDelta:
    """A piece of text the model has just written, sent only when the turn
    asked for text deltas. ``message_id`` names the stretch of text it belongs
    to: one per stretch the model writes between its calls — a call ends one,
    and the text after it is a new one — chosen by the driver. The pieces of a
    stretch joined are what the model wrote; the finished text still travels
    as it always has (``TextProgress``, ``Answered``, the result)."""

    message_id: str
    text: str
    type: str = field(default=TEXT_DELTA, init=False)


@dataclass(frozen=True)
class ThoughtDelta:
    """A piece of the model's reasoning as it thinks, sent only when the turn
    asked for thought deltas — and only by a runtime whose model shows its
    reasoning. ``message_id`` as for ``TextDelta``: one per stretch of
    reasoning between calls. Nothing keeps it: the one who asked sees it, no
    record holds it."""

    message_id: str
    text: str
    type: str = field(default=THOUGHT_DELTA, init=False)


@dataclass(frozen=True)
class PlanEntry:
    """One step of the model's plan: what it is, how far along (the runtime's
    word — ``pending``, ``in_progress``, ``completed``), and how much it
    matters (``high``, ``medium``, ``low``; "" when not said)."""

    content: str
    status: str = ""
    priority: str = ""


@dataclass(frozen=True)
class PlanUpdated:
    """The model's plan as it stands now, whole: each update replaces the one
    before. Sent by a runtime that keeps a plan for the model; one that keeps
    none sends nothing (the model may still write its plan as text)."""

    entries: tuple[PlanEntry, ...]
    type: str = field(default=PLAN_UPDATED, init=False)


@dataclass(frozen=True)
class ToolOutput:
    """A piece of what a built-in tool of the runtime's did, sent only when the
    turn asked for tool output — and never for a typed tool of the engine's,
    whose result is the engine's to keep. ``form`` says what it is:
    ``OUTPUT_TEXT`` (``text``, what the tool returned), ``OUTPUT_DIFF`` (a
    change to ``path``: ``old`` replaced by ``new``; ``old`` None when the
    file was written whole) or ``OUTPUT_TERMINAL`` (``text``, what a command
    printed). Like a delta it goes to the one who asked and nowhere else: not
    into a chat, a journal, a trace or the telemetry — a result is where a
    value the agent was granted could surface."""

    call_id: str
    tool: str
    form: str
    text: str = ""
    path: str = ""
    old: str | None = None
    new: str = ""
    type: str = field(default=TOOL_OUTPUT, init=False)
