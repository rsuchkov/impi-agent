# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A turn the engine starts by itself, and what runs it.

A person's message opens a turn through a gateway; the engine opens one on its
own when a task comes due or an application reports an event — a pipeline
finished, a ticket moved — and wants the agent back in the conversation with
its memory. ``TurnRequest`` names the conversation and what the turn is about,
``TurnDispatcher`` runs it where the agent lives (a chat sink, the http hub)
and answers with how it ended. Neutral: the scheduler and an application both
make requests, and a gateway as well as a composition root may run them.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol

from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.chat.types import ConversationRef, EventReport, IncomingMessage

# What waited on a person in a turn lives in the leaf (``ports.turn``), where
# the scope the tools leave it on is; it is part of this port's result too.
from crucible.ports.turn import AWAITING_CONFIRMATION as AWAITING_CONFIRMATION
from crucible.ports.turn import AWAITING_QUESTION as AWAITING_QUESTION
from crucible.ports.turn import ENGINE_TURN_ATTRIBUTE, TurnScope
from crucible.ports.turn import Awaiting as Awaiting


class DispatchError(Exception):
    """The turn could not be started at all — the agent is not live, or the
    conversation cannot be addressed. Distinct from a turn that ran and failed."""


class ConversationBusy(DispatchError):
    """The conversation has a turn running and the dispatcher queues none
    behind it; the same request may be made again once that turn has ended."""


# Where a requested turn's answer goes: into the conversation, as any turn's
# (``post``), or back to whoever asked and nowhere else (``return``) — a
# program running the agent as a step of a process reads it from the result.
REPLY_POST = "post"
REPLY_RETURN = "return"


@dataclass(frozen=True)
class TurnRequest:
    """One engine-started turn, addressed the way a click or a command is.

    ``channel_id`` and ``conversation_id`` are the engine's own keys for the
    conversation (what the session store knows it by: a platform's ids on a
    chat gateway, the realm-namespaced key on the http gateway).
    ``message_id`` is the run's own id, so the flow's replay dedup never
    mistakes two runs for one; ``username`` is who the prompt appears to come
    from, and is never empty — the prompt envelope would render an anonymous
    ``[]:`` line; ``is_from_bot`` says that name is an agent's, so the prompt
    marks it as one. ``event`` is what the turn is about, quoted as data;
    ``text`` then says it in one phrase. ``turn`` is the scope the turn runs
    under (attributes for the tools, secrets the application holds); None lets
    the dispatcher give it one that says nobody is behind this turn."""

    agent: str
    channel_id: str
    conversation_id: str
    kind: str
    text: str
    message_id: str
    user_id: str = ""
    username: str = "scheduler"
    is_from_bot: bool = False
    event: EventReport | None = None
    turn: TurnScope | None = None
    # The scheduled task this turn runs for, "" for any other engine-started
    # turn: an application's dispatcher that keeps its own record of whose
    # request a task was finds it by this.
    task_id: str = ""
    # Where the answer goes (``REPLY_*``): posted into the conversation, or
    # returned to the caller alone — nothing is posted on a chat gateway; the
    # http gateway journals the turn either way, its journal being the
    # conversation. Whether a card the turn raises is posted for a person is
    # not this but ``nobody_waits``.
    reply: str = REPLY_POST
    # The directory the agent's process works in for this turn, "" for its
    # own: a step of a process gets an empty directory of its own, the one
    # place it may write under confinement; another directory restarts the
    # process, as another profile does.
    cwd: str = ""
    # A JSON schema the final answer must match (``answer_shape.shaped``): the
    # flow asks the model once more with what did not match, and a turn that
    # still does not ends ``OFF_SCHEMA``; the result carries the object.
    output_schema: Mapping[str, Any] | None = None
    # Nobody waits in this turn: a program runs it as a step and may wait on
    # a person for hours, which a card inside the turn cannot. The gate then
    # raises no card and a tool that asks a person posts no question; each
    # tells the model at once there is nobody to ask, so it says what it
    # needs and finishes, and the result's ``awaiting`` says what that was. A
    # gated call does not run, unless a person granted exactly that call
    # ahead (``ToolGate.grant_call``) — what the continuation, an ordinary
    # turn, relies on.
    nobody_waits: bool = False


@dataclass(frozen=True)
class TurnResult:
    """How a requested turn ended, and what it said: ``text`` is the final
    answer when the request asked for it back (``REPLY_RETURN``) or the
    gateway keeps a record of it anyway (the http journal), "" otherwise;
    ``flags`` are the notes the turn's tools left (``TurnScope.flag``);
    ``data`` is the answer as the object ``output_schema`` describes, None
    when no schema was asked or the answer did not match; ``awaiting`` is
    what in the turn waited on a person — a call nobody confirmed, a
    question nobody answered — in the order it came up."""

    outcome: TurnOutcome
    text: str = ""
    flags: frozenset[str] = frozenset()
    data: Any = None
    awaiting: tuple[Awaiting, ...] = ()


class TurnDispatcher(Protocol):
    """Runs an engine-started turn in the request's conversation, with the
    agent's memory, and reports how it ended and what it said. Raises
    DispatchError if it never started."""

    async def run_turn(self, request: TurnRequest) -> TurnResult: ...


def requested_message(
    request: TurnRequest, ref: ConversationRef, *, turn: TurnScope, gateway: str = ""
) -> IncomingMessage:
    """The message a dispatcher hands the agent's sink for a request: addressed
    to the agent by definition and not typed by a human — the two flags a
    command sets — marked as the engine's own turn, and carrying the event.
    ``turn`` is the scope the dispatcher settled on; a request's own scope
    comes through with the dispatcher's turn id and fresh flags, since a flag
    a tool leaves must not outlive the turn it was left in. A request with no
    scope of its own gets the dispatcher's, marked ``ENGINE_TURN_ATTRIBUTE``:
    the promise ``TurnRequest.turn`` makes, kept here for every dispatcher.
    Either scope says whether anybody waits in the turn (``nobody_waits``).
    ``gateway`` is the one the dispatcher sends it through, when it knows."""
    if request.turn is not None:
        scope = replace(
            request.turn, turn_id=turn.turn_id, flags=set(), awaiting=[], nobody_waits=request.nobody_waits,
        )
    else:
        scope = replace(
            turn, attributes={**turn.attributes, ENGINE_TURN_ATTRIBUTE: "1"}, awaiting=[],
            nobody_waits=request.nobody_waits,
        )
    return IncomingMessage(
        ref=ref,
        text=request.text,
        user_id=request.user_id,
        username=request.username,
        is_from_bot=request.is_from_bot,
        kind=request.kind,
        mentioned=True,
        synthetic=True,
        engine_started=True,
        event=request.event,
        turn=scope,
        gateway=gateway,
        cwd=request.cwd,
        output_schema=request.output_schema,
    )


def requested_result(
    outcome: TurnOutcome, message: IncomingMessage, *, text: str = "", data: Any = None,
) -> TurnResult:
    """The result a dispatcher answers a request with, once the turn on
    ``message`` (``requested_message``'s) ended: what the turn's tools left on
    its scope — the flags, and what waited on a person — beside the outcome."""
    scope = message.turn
    return TurnResult(
        outcome, text=text, data=data,
        flags=frozenset(scope.flags) if scope is not None else frozenset(),
        awaiting=tuple(scope.awaiting) if scope is not None else (),
    )
