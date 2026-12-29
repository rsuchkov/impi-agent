# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""TurnJournal: the event log a client reads a turn from, by cursor.

A chat platform shows a reply where it lands; a program has to be told. So
everything a turn produces — the tools it ran, the cards it put up, its
answer, how it ended — is appended here with a sequence number, and the client
reads from where it left off. The journal outlives the turn by a retention
window so a client that was away (a page reload, a dropped socket) can still
catch up.

One vocabulary for every gateway with no platform behind it: the http and mcp
gateways keep a journal per turn, the ws gateway one per conversation whose
sequence runs on across turns — each event then says which turn it is
about (``about``, what the gateway wraps it in on its wire). The event
words, the card's wire shape and what a runtime event becomes in a journal
are the same either way.
"""

import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from crucible.ports.agent.events import (
    CallAwaiting,
    PlanUpdated,
    TextProgress,
    ToolFinished,
    ToolStarted,
)
from crucible.ports.agent.session_control import (
    RUNTIME_COMMANDS,
    SESSION_MODES,
    CommandsAvailable,
    SessionModes,
)
from crucible.ports.chat.types import Action, ApprovalCard, FormField
from crucible.ports.traces import TurnCalls

STATUS_RUNNING = "running"
STATUS_AWAITING_INPUT = "awaiting_input"  # a card is up: the turn waits on the person
STATUS_DONE = "done"
STATUS_FAILED = "failed"

EV_TURN_STARTED = "turn.started"
EV_TOOL_STARTED = "tool.started"
EV_TOOL_FINISHED = "tool.finished"
EV_PROGRESS = "progress"  # the model's remark on the way to its next call
EV_PLAN = "plan"  # the model's plan as it stands now, whole (entries: content, status, priority)
EV_TOOL_AWAITING = "tool.awaiting"  # the call waits on the person: its card is up
# The runtime's session modes and its own commands, for an agent whose profile
# hands them to a client (``runtime.session_control``): the mode in effect and
# those offered (id, name, description); the commands (name, description, inputHint).
EV_SESSION_MODES = SESSION_MODES
EV_RUNTIME_COMMANDS = RUNTIME_COMMANDS
EV_MESSAGE = "message"
EV_MESSAGE_JOINED = "message.joined"  # a message of yours was put to the running turn (clientMessageId)
EV_MESSAGE_READ = "message.read"  # the model read it; from here the turn answers it too
EV_NOTICE = "notice"
EV_ACTIONS = "actions"  # a question with controls (what the runtime asks mid-turn)
EV_CONFIRMATION = "confirmation"  # a request for a yes, as data: who asks, what for, the facts
EV_CONFIRMATION_UPDATED = "confirmation.updated"  # the same post rewritten: a verdict, a folded notice
EV_ACTIONS_RETIRED = "actions.retired"  # its controls are gone; `text` replaces it
EV_CARDS = "cards"  # a message built from cards; the same postId again = redraw it
EV_FILE = "file"
EV_TURN_FINISHED = "turn.finished"

# Who opened a turn, on its first journal event: the caller's message, or the
# engine by itself (a scheduled task, an event the application reported).
STARTED_BY_CALLER = "caller"
STARTED_BY_ENGINE = "engine"

# How long a journal stays readable once its turn has ended (http) or once an
# event was written (ws), in seconds.
JOURNAL_RETENTION_S = 600.0


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class TurnEvent:
    """One event of a journal. ``about`` is what the event is about, as the
    gateway wraps it on its wire (the conversation, the turn, the agent) — not
    part of the event itself."""

    seq: int
    at: str
    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    about: Mapping[str, Any] = field(default_factory=dict)
    written: float = 0.0  # monotonic seconds, for the retention

    def to_wire(self) -> dict[str, Any]:
        return {"seq": self.seq, "at": self.at, "type": self.type, **self.payload}


class TurnJournal:
    """``kept`` bounds how many events the journal holds (None: all of them);
    past it the oldest go, and ``oldest`` says where what is held begins.
    ``cursor`` is the sequence number it goes on from (a journal begun again)."""

    def __init__(self, *, kept: int | None = None, cursor: int = 0) -> None:
        self.status = STATUS_RUNNING
        self.finished_at: float | None = None  # loop time, for retention
        self._kept = kept
        self._events: list[TurnEvent] = []
        self._cursor = cursor
        # Replaced on every change: a waiter holds the Event that was current
        # when it started, so a change it has not seen yet always wakes it.
        self._changed = asyncio.Event()

    @property
    def cursor(self) -> int:
        return self._cursor

    @property
    def oldest(self) -> int:
        """The sequence number of the oldest event held; one past the cursor
        when none is."""
        return self._events[0].seq if self._events else self._cursor + 1

    @property
    def finished(self) -> bool:
        return self.finished_at is not None

    def emit(self, event_type: str, about: Mapping[str, Any] | None = None, /, **payload: Any) -> TurnEvent:
        self._cursor += 1
        event = TurnEvent(
            seq=self._cursor, at=now_iso(), type=event_type, payload=payload,
            about=dict(about or {}), written=time.monotonic(),
        )
        self._events.append(event)
        if self._kept is not None and len(self._events) > self._kept:
            del self._events[: len(self._events) - self._kept]
        self._wake()
        return event

    def forget_before(self, moment: float) -> None:
        """Drop the events written before ``moment`` (monotonic seconds)."""
        self._events = [e for e in self._events if e.written >= moment]

    def set_status(self, status: str) -> None:
        if not self.finished:
            self.status = status
            self._wake()

    def finish(self, status: str) -> None:
        self.status = status
        self.finished_at = asyncio.get_running_loop().time()
        self._wake()

    def since(self, after: int) -> list[TurnEvent]:
        return [e for e in self._events if e.seq > after]

    async def wait(self, after: int, max_wait_s: float) -> list[TurnEvent]:
        """Events newer than ``after``; waits up to ``max_wait_s`` for a change
        when there are none yet and the turn is still going."""
        found = self.since(after)
        if found or max_wait_s <= 0 or self.finished:
            return found
        changed = self._changed
        try:
            await asyncio.wait_for(changed.wait(), max_wait_s)
        except asyncio.TimeoutError:
            return []
        return self.since(after)

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()


def journal_call_event(
    journal: TurnJournal, calls: TurnCalls, event: object, about: Mapping[str, Any] | None = None,
) -> None:
    """What a runtime event of the turn's tool activity becomes in a journal:
    a call started (with what kind of call it is, its title and the files it
    names, for a built-in) or finished, the model's remark on the way, its
    plan, a call now waiting on the person, the runtime's session modes and
    its own commands where the agent hands them to a client — and nothing for
    any other event:
    a delta or a tool's output is for the one following live, never written
    here. ``calls`` is the turn's record of its calls, fed here first."""
    changed = calls.on_event(event)
    if isinstance(event, ToolStarted):
        journal.emit(
            EV_TOOL_STARTED, about, callId=event.call_id, tool=event.tool, caption=event.caption,
            kind=event.kind, title=event.title, locations=list(event.locations),
        )
    elif isinstance(event, PlanUpdated):
        journal.emit(EV_PLAN, about, entries=[
            {"content": entry.content, "status": entry.status, "priority": entry.priority} for entry in event.entries
        ])
    elif isinstance(event, TextProgress):
        journal.emit(EV_PROGRESS, about, text=event.text)
    elif isinstance(event, ToolFinished):
        journal.emit(EV_TOOL_FINISHED, about, callId=event.call_id, tool=event.tool, ok=not event.is_error)
    elif isinstance(event, SessionModes):
        journal.emit(EV_SESSION_MODES, about, **wire_modes(event))
    elif isinstance(event, CommandsAvailable):
        journal.emit(EV_RUNTIME_COMMANDS, about, commands=[
            {"name": command.name, "description": command.description, "inputHint": command.input_hint}
            for command in event.commands
        ])
    elif isinstance(event, CallAwaiting):
        waiting = calls.awaiting
        if changed and waiting is not None:  # names a running call; one that does not is not news
            journal.emit(EV_TOOL_AWAITING, about, callId=waiting.call_id, tool=waiting.tool, caption=waiting.caption)


def wire_modes(modes: SessionModes) -> dict[str, Any]:
    """The session's modes as the contract carries them: the one in effect,
    and every one offered."""
    return {
        "current": modes.current,
        "available": [{"id": mode.id, "name": mode.name, "description": mode.description} for mode in modes.available],
    }


def wire_card(card: ApprovalCard) -> dict:
    """The card as the contract carries it: data, nothing rendered."""
    return {
        "agent": card.agent,
        "icon": card.icon,
        "headline": card.headline,
        "title": card.title,
        "tool": card.tool,
        "displayName": card.display_name,
        "askedThrough": card.asked_through,
        "fields": [
            {"label": r.label, "value": r.value, "before": r.before, "passage": r.passage}
            for r in card.fields
        ],
        "block": (
            {"label": card.block_label, "text": card.block, "language": card.block_language} if card.block else None
        ),
        "danger": card.danger,
        "expiresAt": card.expires_at,
        "verdict": card.verdict,
        "grantS": card.grant_s,
        # What the application asks the person to choose, and what is chosen
        # now: answered with the click (``answers`` in an action, by name).
        "inputs": [wire_card_field(f) for f in card.inputs.fields] if card.inputs is not None else [],
        "answers": dict(card.answers),
    }


def wire_card_field(field: FormField) -> dict:
    """One of a card's fields as the contract carries it: its name, what a
    person reads, its type, its options (value, label, group) and what it
    starts at."""
    return {
        "name": field.name,
        "label": field.label,
        "type": field.type,
        "optional": field.optional,
        "helpText": field.help_text,
        "options": [{"value": c.value, "label": c.label, "group": c.group} for c in field.option_choices()],
        "value": field.value,
    }


def wire_action(action: Action) -> dict:
    return {
        "id": action.id,
        "label": action.label,
        "value": action.value,
        "style": action.style,
        "kind": action.kind,
        "options": [{"label": c.label, "value": c.value} for c in action.options],
    }


def wire_cards(cards) -> list[dict]:
    """A message built from cards, as the contract carries it."""
    return [
        {
            "text": c.text, "accent": c.accent, "actions": [wire_action(a) for a in c.actions],
            "steps": [{"id": s.id, "title": s.title, "state": s.state, "note": s.note} for s in c.steps],
        }
        for c in cards
    ]


# How much of a turn's answer is handed back whole to a program that asked:
# an MCP client's tool result, a ``TurnResult``.
ANSWER_MAX = 100_000


def answer_of(journal: "TurnJournal") -> str:
    """What the turn said, out of its journal: its replies, else its notices
    (how it ended, when it said nothing else) — a notice owed from before the
    turn always told; the files it sent, by name."""
    replies: list[str] = []
    notices: list[str] = []
    owed: list[str] = []
    files: list[str] = []
    for event in journal.since(0):
        if event.type == EV_MESSAGE:
            replies.append(str(event.payload.get("text", "")))
        elif event.type == EV_NOTICE and event.payload.get("owed"):
            owed.append(str(event.payload.get("text", "")))
        elif event.type == EV_NOTICE:
            notices.append(str(event.payload.get("text", "")))
        elif event.type == EV_FILE:
            if caption := event.payload.get("text"):
                replies.append(str(caption))
            files.append(str(event.payload.get("name", "")))
    parts = owed + (replies or notices)
    if files:
        parts.append("Files the agent produced (kept in its conversation): " + ", ".join(files))
    return "\n\n".join(part for part in parts if part)[:ANSWER_MAX]
