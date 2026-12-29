# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""WsTurns: the turns of ws conversations whose service follows them whole.

A service that said ``hello`` with the ``turns`` feature (protocol 2) reads a
conversation the way an http caller reads a turn: as a journal of events in
the http vocabulary (``gateways.journal``) — a turn starting, its tools, its
cards, its answer, how it ended. Here the journal is the conversation's, not
one turn's: its sequence runs on across turns and every event carries the turn
it belongs to, so a service that reconnects asks for what came after the last
number it saw and gets exactly that. Kept in memory for the retention window
and up to a number of events per conversation.

The cards a turn puts up are live here: their controls are kept by post id
until answered, retired or the conversation's journal is let go, so an
``action`` frame can name one.

The deltas a turn sends — the text as it is written, the reasoning — are not
journaled: they go to the service while it is connected and nowhere else. Nor
is what the runtime's built-in tools did (``tool_output`` frames), sent only to
a service granted it.
"""

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from crucible.gateways.journal import (
    EV_TURN_FINISHED,
    EV_TURN_STARTED,
    JOURNAL_RETENTION_S,
    STARTED_BY_CALLER,
    STARTED_BY_ENGINE,
    TurnEvent,
    TurnJournal,
    journal_call_event,
)
from crucible.gateways.ws.events import split_conversation
from crucible.ports.agent.events import OUTPUT_DIFF, TextDelta, ThoughtDelta, ToolOutput
from crucible.ports.agent.runtime import Deltas
from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.chat.types import Action, IncomingMessage
from crucible.ports.traces import TurnCalls

# How many events one conversation's journal holds; past it the oldest go,
# and a service that asks from before them is told of the gap.
CONVERSATION_EVENTS_KEPT = 500
# How many conversations' last sequence numbers are remembered after their
# journals were let go, so a journal begun again goes on from there.
_CURSORS_REMEMBERED = 10_000

# The frame a delta travels in, and what it carries (its ``kind``).
FRAME_DELTA = "delta"
DELTA_KIND_TEXT = "text"
DELTA_KIND_THOUGHT = "thought"
# The frame a built-in tool's output travels in, and how much of each of its
# texts (``text``, ``old``, ``new``) it carries: past it the text is cut and
# the frame says so (``cut``) — a file read whole is not a frame's to carry.
FRAME_TOOL_OUTPUT = "tool_output"
TOOL_OUTPUT_TEXT_MAX = 100_000


@dataclass
class _Posted:
    """A card's live controls: whose card, the controls, and the turn it came in."""

    agent: str
    actions: tuple[Action, ...]
    turn_id: str


@dataclass
class _Conversation:
    journal: TurnJournal
    posted: dict[str, _Posted] = field(default_factory=dict)


# Where an event or a delta goes once journaled: (internal conversation, frame).
Publish = Callable[[str, dict[str, Any]], None]


class WsTurns:
    def __init__(
        self, publish: Publish, *, retention_s: float = JOURNAL_RETENTION_S,
        events_kept: int = CONVERSATION_EVENTS_KEPT,
    ) -> None:
        self._publish = publish
        self._retention = retention_s
        self._events_kept = events_kept
        self._conversations: dict[str, _Conversation] = {}
        self._cursors: OrderedDict[str, int] = OrderedDict()
        self._running: dict[tuple[str, str], str] = {}  # (agent, conversation) -> its turn's id
        self._post_conversation: dict[str, str] = {}  # post id -> its conversation

    # -- the journal ------------------------------------------------------------

    def _conversation(self, conversation: str) -> _Conversation:
        found = self._conversations.get(conversation)
        if found is None:
            journal = TurnJournal(kept=self._events_kept, cursor=self._cursors.pop(conversation, 0))
            found = self._conversations[conversation] = _Conversation(journal)
        return found

    def journal(self, conversation: str) -> TurnJournal | None:
        """The conversation's journal, if one is kept."""
        return self._conversations[conversation].journal if conversation in self._conversations else None

    def cursor(self, conversation: str) -> int:
        """The last sequence number the conversation's journal reached, kept or not."""
        found = self._conversations.get(conversation)
        return found.journal.cursor if found is not None else self._cursors.get(conversation, 0)

    def emit(self, agent: str, conversation: str, event_type: str, /, **payload: Any) -> TurnEvent:
        """Journal an event of ``agent``'s in the conversation, in the turn it
        runs there ("" outside one), and hand it on."""
        return self._emit(agent, conversation, self._running.get((agent, conversation), ""), event_type, **payload)

    def _emit(self, agent: str, conversation: str, turn_id: str, event_type: str, /, **payload: Any) -> TurnEvent:
        _, client_id = split_conversation(conversation)
        about = {"agent": agent, "conversation_id": client_id, "turn_id": turn_id}
        event = self._conversation(conversation).journal.emit(event_type, about, **payload)
        self._publish(conversation, event_frame(event))
        return event

    def call_event(self, agent: str, conversation: str, turn_id: str, calls: TurnCalls, event: object) -> None:
        """Journal what a runtime event of the turn's tool activity comes to
        (``journal_call_event``), and hand it on."""
        _, client_id = split_conversation(conversation)
        journal = self._conversation(conversation).journal
        before = journal.cursor
        journal_call_event(journal, calls, event, {"agent": agent, "conversation_id": client_id, "turn_id": turn_id})
        for written in journal.since(before):
            self._publish(conversation, event_frame(written))

    def sweep(self, now: float | None = None) -> None:
        """Let go of what is past the retention: events written before it, and
        a conversation's journal once it holds none and no turn runs there."""
        moment = (time.monotonic() if now is None else now) - self._retention
        running = {conversation for _, conversation in self._running}
        for conversation, state in list(self._conversations.items()):
            state.journal.forget_before(moment)
            if state.journal.since(0) or conversation in running:
                continue
            del self._conversations[conversation]
            for post_id in state.posted:
                self._post_conversation.pop(post_id, None)
            self._cursors[conversation] = state.journal.cursor
            while len(self._cursors) > _CURSORS_REMEMBERED:
                self._cursors.popitem(last=False)

    # -- turns ------------------------------------------------------------------

    def follow(
        self, agent: str, msg: IncomingMessage, turn_id: str, deltas: Deltas,
        send_live: Callable[[str, dict[str, Any]], None],
    ) -> "WsFollowedTurn":
        """Open the turn ``turn_id`` of ``agent`` in the message's conversation."""
        conversation = msg.conversation_id
        self.sweep()
        self._running[(agent, conversation)] = turn_id
        self._emit(
            agent, conversation, turn_id, EV_TURN_STARTED,
            startedBy=STARTED_BY_ENGINE if msg.engine_started else STARTED_BY_CALLER,
        )
        return WsFollowedTurn(self, agent, conversation, turn_id, deltas, send_live)

    def finish(self, agent: str, conversation: str, turn_id: str, /, **account: Any) -> None:
        self._emit(agent, conversation, turn_id, EV_TURN_FINISHED, **account)
        if self._running.get((agent, conversation)) == turn_id:
            del self._running[(agent, conversation)]
        # A card of the turn's that is still up answers nobody now.
        state = self._conversations.get(conversation)
        if state is not None:
            for post_id in [p for p, posted in state.posted.items() if posted.turn_id == turn_id and turn_id]:
                self.forget_post(post_id)

    # -- cards --------------------------------------------------------------------

    def hold_post(self, agent: str, conversation: str, post_id: str, actions: tuple[Action, ...]) -> None:
        """Keep a card's controls so an ``action`` frame can answer them."""
        self._conversation(conversation).posted[post_id] = _Posted(
            agent, actions, self._running.get((agent, conversation), ""),
        )
        self._post_conversation[post_id] = conversation

    def conversation_of(self, post_id: str) -> str | None:
        """The conversation a card was posted in, while it is known."""
        return self._post_conversation.get(post_id)

    def posted(self, conversation: str, post_id: str) -> tuple[str, tuple[Action, ...]] | None:
        """(agent, controls) of a card of the conversation's, while it is live."""
        state = self._conversations.get(conversation)
        found = state.posted.get(post_id) if state is not None else None
        return (found.agent, found.actions) if found is not None else None

    def forget_post(self, post_id: str) -> None:
        conversation = self._post_conversation.pop(post_id, None)
        state = self._conversations.get(conversation) if conversation is not None else None
        if state is not None:
            state.posted.pop(post_id, None)


class WsFollowedTurn:
    """One turn as its service follows it (``FollowedTurn``): the tool activity
    goes to the conversation's journal, the deltas the service was granted
    straight to it, and the ending as ``turn.finished``."""

    def __init__(
        self, turns: WsTurns, agent: str, conversation: str, turn_id: str, deltas: Deltas,
        send_live: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self._turns = turns
        self._agent = agent
        self._conversation = conversation
        self._turn_id = turn_id
        self._deltas = deltas
        self._send_live = send_live
        self._calls = TurnCalls()
        self._started = time.monotonic()

    @property
    def deltas(self) -> Deltas:
        return self._deltas

    def on_event(self, event: object) -> None:
        if isinstance(event, TextDelta):
            if self._deltas.text:
                self._delta(DELTA_KIND_TEXT, event.message_id, event.text)
            return
        if isinstance(event, ThoughtDelta):
            if self._deltas.thoughts:
                self._delta(DELTA_KIND_THOUGHT, event.message_id, event.text)
            return
        if isinstance(event, ToolOutput):
            if self._deltas.tool_output:
                self._tool_output(event)
            return
        self._turns.call_event(self._agent, self._conversation, self._turn_id, self._calls, event)

    def _delta(self, kind: str, message_id: str, text: str) -> None:
        _, client_id = split_conversation(self._conversation)
        self._send_live(self._conversation, {
            "type": FRAME_DELTA, "agent": self._agent, "conversation_id": client_id, "turn_id": self._turn_id,
            "message_id": message_id, "kind": kind, "text": text,
        })

    def _tool_output(self, output: ToolOutput) -> None:
        _, client_id = split_conversation(self._conversation)
        frame: dict[str, Any] = {
            "type": FRAME_TOOL_OUTPUT, "agent": self._agent, "conversation_id": client_id, "turn_id": self._turn_id,
            "call_id": output.call_id, "tool": output.tool, "form": output.form,
        }
        texts = {"path": output.path, "old": output.old, "new": output.new} if output.form == OUTPUT_DIFF else {"text": output.text}
        for key, value in texts.items():
            if isinstance(value, str) and len(value) > TOOL_OUTPUT_TEXT_MAX and key != "path":
                value = value[:TOOL_OUTPUT_TEXT_MAX]
                frame["cut"] = True
            frame[key] = value
        self._send_live(self._conversation, frame)

    async def end(self, outcome: TurnOutcome) -> None:
        self._turns.finish(
            self._agent, self._conversation, self._turn_id,
            outcome=outcome.name.lower(), durationS=round(time.monotonic() - self._started, 1),
            calls=len(self._calls), failedCalls=self._calls.failed,
        )


def event_frame(event: TurnEvent) -> dict[str, Any]:
    """A journaled event as the service reads it: the conversation, the turn
    and the agent around it, its number, and the event itself as the http
    journal carries it."""
    return {"type": "event", **event.about, "seq": event.seq, "event": event.to_wire()}
