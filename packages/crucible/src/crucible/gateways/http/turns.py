"""HttpTurns: the turns in flight on the HTTP gateway, and the journals a
client reads them from.

One running turn per conversation — a second message while one runs is refused
with the running turn's id, so the client follows it instead of the engine
quietly batching two requests into one answer. A repeated client message id
returns the turn it already started, so a retried request is not a second
turn. The turn's journal stays readable for a retention window after it ends.

Also the flow's ``TurnTracer``: the runtime's tool events for a turn go into
that turn's journal, which is how the client gets "searching…" while it waits.

And the confirmation cards a conversation holds outside any turn of this
gateway's: a card raised by a turn running on another gateway is forwarded
here as to every gateway the conversation is live in, and a client with no
turn to follow asks the conversation what it is waiting on.
"""

import asyncio
import logging
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from crucible.gateways.http.journal import (
    EV_NOTICE,
    EV_PROGRESS,
    EV_TOOL_AWAITING,
    EV_TOOL_FINISHED,
    EV_TOOL_STARTED,
    EV_TURN_FINISHED,
    EV_TURN_STARTED,
    STATUS_DONE,
    STATUS_FAILED,
    TurnJournal,
    now_iso,
)
from crucible.ports.agent.events import (
    CallAwaiting,
    TextProgress,
    ToolFinished,
    ToolStarted,
)
from crucible.ports.chat.flow import Joined, TurnOutcome
from crucible.ports.chat.gateway import GATEWAY_HTTP
from crucible.ports.chat.interactions import actions_to_json, approval_card_to_json
from crucible.ports.chat.types import Action, ApprovalCard, IncomingMessage
from crucible.ports.held_cards import HeldCard, HeldCards
from crucible.ports.owed_notices import OwedNotice, OwedNotices
from crucible.ports.traces import TraceRecord, Traces, TurnCalls, encode_calls

logger = logging.getLogger(__name__)

# Who opened a turn, on its first journal event: the caller's message, or the
# engine by itself (a scheduled task, an event the application reported).
STARTED_BY_CALLER = "caller"
STARTED_BY_ENGINE = "engine"

# Which outcomes count as the turn having worked. The names travel to the
# client lower-cased (`replied`, `timeout`, …) and are part of the contract.
_FAILED = frozenset({TurnOutcome.TIMEOUT, TurnOutcome.ERROR})


class TurnInProgress(Exception):
    """The conversation already has a turn running; carries its id."""

    def __init__(self, turn_id: str) -> None:
        super().__init__(f"a turn is already running: {turn_id}")
        self.turn_id = turn_id


@dataclass(frozen=True)
class JoinedMessage:
    """A message that joined a running turn: the client's id of it, the sink's
    handle (its ``read`` says whether the model got to it) and the message."""

    client_message_id: str
    joined: Joined
    message: IncomingMessage


class InMemoryOwedNotices:
    """The owed notices of one process — for a gateway with no store behind
    it (a test, a single-process application). With replicas, they go in the
    shared store, or a replica owes only what its own turns were told."""

    def __init__(self) -> None:
        self._records: list[OwedNotice] = []

    async def owe_notice(self, record: OwedNotice) -> None:
        self._records.append(record)

    async def owed_notices(self, conversation: str, owner: str) -> list[OwedNotice]:
        return [r for r in self._records if r.conversation == conversation and r.owner in (owner, "")]

    async def settle_notices(self, conversation: str, owner: str) -> None:
        self._records = [r for r in self._records if not (r.conversation == conversation and r.owner in (owner, ""))]

    async def drop_notices_before(self, owed_at: str) -> int:
        kept = [r for r in self._records if r.owed_at >= owed_at]
        dropped = len(self._records) - len(kept)
        self._records = kept
        return dropped


@dataclass(eq=False)
class Turn:
    id: str
    agent: str
    conversation: str  # the engine-side key (realm-namespaced)
    owner: str  # who may read it: the caller's realm/user
    client_message_id: str
    journal: TurnJournal
    started_by: str = STARTED_BY_CALLER
    runtime_session_id: str = ""  # learned when the flow begins the turn
    # The controls this turn has put up, by post id, so a click can be matched
    # to the action it names — and the token in that action's context. Cleared
    # when the turn ends: a card left over from a finished turn answers nobody.
    posted: dict[str, tuple[Action, ...]] = field(default_factory=dict)
    # The posts the turn is waiting on (a confirmation card), as opposed to a
    # screen it merely drew: the status says "awaiting input" while any is up.
    blocking: set[str] = field(default_factory=set)
    # The tool calls so far, from the runtime's events; the record's token once
    # the turn has ended and the record is written ("" when it called no tool,
    # or no store keeps records). Loop time at the start, for `durationS`.
    calls: TurnCalls = field(default_factory=TurnCalls)
    trace_token: str = ""
    started_at: float = 0.0
    # Messages put to the turn while it ran, to run as the next turn when the
    # model never got to them.
    joined: list["JoinedMessage"] = field(default_factory=list)


class _Trace:
    """The flow's view of a turn: feed it the runtime's events. They go to the
    caller's journal as they come, and into the turn's record of calls, which
    is written to the store when the turn ends — the same record the chat
    widget keeps, read back by its token after the journal is gone."""

    def __init__(self, turn: Turn | None, traces: Traces | None, created_at: str) -> None:
        self._turn = turn
        self._traces = traces
        self._created_at = created_at

    def on_event(self, event: object) -> None:
        if self._turn is None:
            return
        changed = self._turn.calls.on_event(event)
        if isinstance(event, ToolStarted):
            self._turn.journal.emit(
                EV_TOOL_STARTED, callId=event.call_id, tool=event.tool, caption=event.caption
            )
        elif isinstance(event, TextProgress):
            self._turn.journal.emit(EV_PROGRESS, text=event.text)
        elif isinstance(event, ToolFinished):
            self._turn.journal.emit(
                EV_TOOL_FINISHED, callId=event.call_id, tool=event.tool, ok=not event.is_error
            )
        elif isinstance(event, CallAwaiting):
            waiting = self._turn.calls.awaiting
            if changed and waiting is not None:  # names a running call; one that does not is not news
                self._turn.journal.emit(
                    EV_TOOL_AWAITING, callId=waiting.call_id, tool=waiting.tool, caption=waiting.caption
                )

    async def end(self, *, interrupted: bool = False) -> None:
        # The ending itself is reported from the outcome (`finish`); here the
        # calls are written, before `turn.finished` names their token.
        turn = self._turn
        if turn is None or self._traces is None or not len(turn.calls):
            return
        token = uuid.uuid4().hex
        try:
            await self._traces.create_trace(TraceRecord(
                token=token, agent=turn.agent, conversation_id=turn.conversation,
                created_at=self._created_at, finished_at=now_iso(),
                calls=encode_calls(turn.calls.calls), owner=turn.owner,
            ))
        except Exception:
            logger.warning("the calls of turn %s could not be recorded", turn.id, exc_info=True)
            return
        turn.trace_token = token


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


class InMemoryHeldCards:
    """The held cards of one process — for a gateway with no store behind it
    (a test, a single-process application). With replicas, the cards go in
    the shared store, or a replica shows only what its own turns raised."""

    def __init__(self) -> None:
        self._by_post: dict[str, HeldCard] = {}

    async def hold_card(self, record: HeldCard) -> None:
        self._by_post[record.post_id] = record

    async def held_cards(self, gateway: str, conversation: str) -> list[HeldCard]:
        return [c for c in self._by_post.values() if c.gateway == gateway and c.conversation == conversation]

    async def held_card(self, post_id: str) -> HeldCard | None:
        return self._by_post.get(post_id)

    async def release_card(self, post_id: str) -> None:
        self._by_post.pop(post_id, None)


class HttpTurns:
    def __init__(
        self, *, journal_retention_s: float = 600.0, remembered: int = 10_000,
        cards: HeldCards | None = None, traces: Traces | None = None,
        notices: OwedNotices | None = None, owed_retention_s: float = 86_400.0,
    ) -> None:
        self._retention = journal_retention_s
        self._remembered = remembered
        # Where a turn's calls are kept once it has ended (None: nowhere — the
        # journal alone, for its retention).
        self._traces = traces
        self._by_id: dict[str, Turn] = {}
        self._active: dict[str, Turn] = {}  # conversation -> its running turn
        # Cards conversations hold outside any turn of this gateway's: in the
        # application's store, so every replica of the gateway shows them.
        self._cards: HeldCards = cards if cards is not None else InMemoryHeldCards()
        # Notices said to a conversation while no turn of it ran — a task
        # called off after the turn, say: nobody was reading, so they are owed
        # to the caller the conversation's last turn ran for, in the store so
        # every replica owes the same, and forgotten after ``owed_retention_s``.
        self._notices: OwedNotices = notices if notices is not None else InMemoryOwedNotices()
        self._owed_retention = owed_retention_s
        self._last_owner: dict[str, str] = {}  # conversation -> the owner of its last turn
        # Set while nothing runs; what a hub draining before shutdown waits on.
        self.idle = asyncio.Event()
        self.idle.set()
        # (conversation, client message id) -> turn id, bounded: a retry of a
        # message from a while ago is the same turn, one from an hour ago is new.
        self._by_message: OrderedDict[tuple[str, str], str] = OrderedDict()

    # -- starting and ending ---------------------------------------------------

    def start(
        self, *, agent: str, conversation: str, owner: str, client_message_id: str,
        started_by: str = STARTED_BY_CALLER, turn_id: str | None = None,
    ) -> tuple[Turn, bool]:
        """A new turn for the conversation, or the one this message already
        started (``created`` False). Raises TurnInProgress when another message
        of the conversation is still being answered. ``turn_id`` names the turn
        ahead of time, for a caller that has already told clients of it."""
        known = self._by_message.get((conversation, client_message_id))
        if known is not None and known in self._by_id:
            return self._by_id[known], False
        running = self._active.get(conversation)
        if running is not None:
            raise TurnInProgress(running.id)
        turn_id = turn_id or uuid.uuid4().hex
        turn = Turn(
            id=turn_id, agent=agent, conversation=conversation, owner=owner,
            client_message_id=client_message_id, journal=TurnJournal(turn_id),
            started_by=started_by,
        )
        turn.started_at = asyncio.get_running_loop().time()
        self._by_id[turn_id] = turn
        self._active[conversation] = turn
        self.idle.clear()
        self._by_message[(conversation, client_message_id)] = turn_id
        while len(self._by_message) > self._remembered:
            self._by_message.popitem(last=False)
        turn.journal.emit(EV_TURN_STARTED, startedBy=started_by)
        self._last_owner[conversation] = owner
        return turn, True

    async def replay_owed(self, turn: Turn) -> None:
        """Open the turn's journal with what the conversation owes its owner —
        said while nothing ran — ahead of anything the turn says, so the
        client reads it as part of this answer; then the debt is settled.
        Notices nobody came back for in ``owed_retention_s`` are dropped here."""
        owed = await self._notices.owed_notices(turn.conversation, turn.owner)
        for notice in owed:
            turn.journal.emit(EV_NOTICE, code=notice.code, text=notice.text, owed=True)
        if owed:
            await self._notices.settle_notices(turn.conversation, turn.owner)
        await self._notices.drop_notices_before(_iso(datetime.now(timezone.utc) - timedelta(seconds=self._owed_retention)))

    async def owe(self, conversation: str, *, code: str, text: str) -> None:
        """A notice for a conversation with no turn running: owed to the caller
        its last turn ran for — the one who comes back — kept for the turn that
        comes next and shown meanwhile as pending."""
        await self._notices.owe_notice(OwedNotice(
            conversation=conversation, owner=self._last_owner.get(conversation, ""),
            code=code, text=text, owed_at=_iso(datetime.now(timezone.utc)),
        ))

    async def owed(self, conversation: str, owner: str) -> list[OwedNotice]:
        """The notices a conversation owes ``owner``, oldest first; they stay owed."""
        return await self._notices.owed_notices(conversation, owner)

    def remember(self, conversation: str, client_message_id: str, turn: Turn) -> None:
        """Know ``client_message_id`` as ``turn``'s too — a message that joined
        it, or one it was started for beside another — so a retry of it finds
        the turn rather than starting one."""
        self._by_message[(conversation, client_message_id)] = turn.id
        while len(self._by_message) > self._remembered:
            self._by_message.popitem(last=False)

    def forget_message(self, conversation: str, client_message_id: str) -> None:
        """No longer know ``client_message_id`` by the turn it joined: it is
        about to start a turn of its own."""
        self._by_message.pop((conversation, client_message_id), None)

    def finish(self, turn: Turn, outcome: TurnOutcome, *, next_turn: dict[str, Any] | None = None) -> None:
        """End the turn. ``next_turn`` — ``{turnId, clientMessageIds}`` — names
        the turn that follows for the messages this one never read, so a
        client goes there for their answer."""
        turn.posted.clear()
        turn.blocking.clear()
        # The turn's own account of itself, so no client has to add it up:
        # how long it took, how many tools it called and how many of them
        # failed, and the token its calls are kept under (see `trace`).
        took = asyncio.get_running_loop().time() - turn.started_at if turn.started_at else 0.0
        account: dict[str, Any] = dict(
            outcome=outcome.name.lower(), durationS=round(took, 1),
            calls=len(turn.calls), failedCalls=turn.calls.failed, traceToken=turn.trace_token,
        )
        if next_turn is not None:
            account["next"] = next_turn
        turn.journal.emit(EV_TURN_FINISHED, **account)
        turn.journal.finish(STATUS_FAILED if outcome in _FAILED else STATUS_DONE)
        if self._active.get(turn.conversation) is turn:
            del self._active[turn.conversation]
        if not self._active:
            self.idle.set()

    def abandon(self, turn: Turn) -> None:
        """The turn never ran (the sink refused, or the engine is stopping)."""
        self.finish(turn, TurnOutcome.ERROR)

    # -- looking up --------------------------------------------------------------

    def known(self, conversation: str, client_message_id: str) -> Turn | None:
        """The turn this message already started, if it is still remembered."""
        turn_id = self._by_message.get((conversation, client_message_id))
        return self._by_id.get(turn_id) if turn_id is not None else None

    def get(self, turn_id: str) -> Turn | None:
        return self._by_id.get(turn_id)

    def active(self, conversation: str) -> Turn | None:
        return self._active.get(conversation)

    def active_count(self) -> int:
        return len(self._active)

    def posted_in(self):
        """The running turns — where a post id can still be acted on."""
        return list(self._active.values())

    # -- cards outside a turn ---------------------------------------------------

    async def hold(
        self, conversation: str, post_id: str, agent: str, card: ApprovalCard, actions: tuple[Action, ...]
    ) -> None:
        """A card the conversation holds with no turn of this gateway's to
        put it in; replaces the same post when it is rewritten."""
        await self._cards.hold_card(HeldCard(
            GATEWAY_HTTP, conversation, post_id, agent,
            approval_card_to_json(card), actions_to_json(actions), now_iso(),
        ))

    async def held_by(self, conversation: str) -> list[HeldCard]:
        """The cards the conversation holds, oldest first."""
        return await self._cards.held_cards(GATEWAY_HTTP, conversation)

    async def held(self, post_id: str) -> HeldCard | None:
        """The held card with this post id, or None."""
        return await self._cards.held_card(post_id)

    async def release(self, post_id: str) -> None:
        """The card's question is over: the verdict came, or it was withdrawn."""
        await self._cards.release_card(post_id)

    def sweep(self, now: float) -> int:
        """Forget finished turns whose journals nobody should poll any more."""
        stale = [
            turn_id
            for turn_id, turn in self._by_id.items()
            if turn.journal.finished_at is not None
            and now - turn.journal.finished_at > self._retention
        ]
        for turn_id in stale:
            del self._by_id[turn_id]
        return len(stale)

    # -- TurnTracer: the flow hands us the runtime's events -----------------------

    def begin(self, record, chat, *, anchor=None, gateway: str = "") -> _Trace:
        """Called by the flow as the turn starts, with the conversation's
        session record — which is where the turn learns its runtime session id
        (what a cancel needs). The journal has no threads: ``anchor`` is moot,
        and so is ``gateway`` — a journal is this gateway's."""
        turn = self._active.get(record.conversation_id)
        if turn is not None:
            turn.runtime_session_id = record.runtime_session_id
        return _Trace(turn, self._traces, now_iso())

    async def trace(self, token: str) -> TraceRecord | None:
        """The calls of a turn that has ended, by the token its `turn.finished`
        carried — kept past the journal's retention, in the store. None when
        no store keeps them, or the token names nothing."""
        return await self._traces.get_trace(token) if self._traces is not None else None
