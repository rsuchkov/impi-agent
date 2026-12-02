"""TurnJournal: the event log of one turn, read by a client that polls.

A chat platform shows a reply where it lands; a program calling over HTTP has
to come back and ask. So everything a turn produces — the tools it ran, the
cards it put up, its answer, how it ended — is appended here with a sequence
number, and the client reads from where it left off. The journal outlives the
turn by a retention window so a client that was away (a page reload) can
still catch up.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

STATUS_RUNNING = "running"
STATUS_AWAITING_INPUT = "awaiting_input"  # a card is up: the turn waits on the person
STATUS_DONE = "done"
STATUS_FAILED = "failed"

EV_TURN_STARTED = "turn.started"
EV_TOOL_STARTED = "tool.started"
EV_TOOL_FINISHED = "tool.finished"
EV_PROGRESS = "progress"  # the model's remark on the way to its next call
EV_TOOL_AWAITING = "tool.awaiting"  # the call waits on the person: its card is up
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


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class TurnEvent:
    seq: int
    at: str
    type: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        return {"seq": self.seq, "at": self.at, "type": self.type, **self.payload}


class TurnJournal:
    def __init__(self, turn_id: str) -> None:
        self.turn_id = turn_id
        self.status = STATUS_RUNNING
        self.finished_at: float | None = None  # loop time, for retention
        self._events: list[TurnEvent] = []
        # Replaced on every change: a waiter holds the Event that was current
        # when it started, so a change it has not seen yet always wakes it.
        self._changed = asyncio.Event()

    @property
    def cursor(self) -> int:
        return self._events[-1].seq if self._events else 0

    @property
    def finished(self) -> bool:
        return self.finished_at is not None

    def emit(self, event_type: str, **payload: Any) -> TurnEvent:
        event = TurnEvent(seq=self.cursor + 1, at=now_iso(), type=event_type, payload=payload)
        self._events.append(event)
        self._wake()
        return event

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
