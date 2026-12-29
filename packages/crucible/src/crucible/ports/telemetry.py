# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Telemetry: what the engine did, told as events, for whoever wants to count.

The engine does not know what a dashboard looks like, which exporter the
deployment runs, or whether anything is kept at all: it reports what happened,
as data — a turn ended, a tool was called, a card was answered — and the
application decides where that goes (a metrics exporter, a log line, a table
of its own). Metrics are what the receiver derives; the engine sends the
facts. Every event is a frozen record of flat fields: names, numbers,
durations; never an object of the engine's, and the text people wrote only
where the producer was told to carry it (``CONTENT_TEXT``: a turn's input and
answer, a tool call's arguments, scrubbed and cut — for a receiver that shows
turns). ``user_id`` is the platform's id as the gateway gave it — a receiver that must
not keep it hashes or maps it (``PersonKey``) on the way out. The events of
one turn share its ``turn_id``, and a turn another agent's turn opened names
that one as ``parent_turn_id`` — on its ``TurnEnded`` and on every event of
its own, so each lands in the asker's trace: a receiver that draws trees
(spans) has what it needs; one that counts ignores both.
"""

import logging
from dataclasses import dataclass
from typing import Protocol

from crucible.ports.agent.runtime import TokenUsage
from crucible.ports.turn import CREDENTIAL_PLATFORM, TurnSecrets
from crucible.redaction import REDACTED, scrub

logger = logging.getLogger(__name__)

# What of a turn's content the events carry: nothing (the default — the
# events are facts, never text), or the text — what the person wrote, what the
# agent answered, a tool call's arguments — for a receiver that shows turns
# (a tracing backend), scrubbed of secrets and cut at ``CONTENT_MAX``.
CONTENT_NONE = "none"
CONTENT_TEXT = "text"
CONTENT_LEVELS = (CONTENT_NONE, CONTENT_TEXT)
CONTENT_MAX = 8000


def content_text(text: str, *, secrets: TurnSecrets | None = None) -> str:
    """``text`` as an event may carry it: the turn's own secret values replaced,
    then what looks like a secret scrubbed (``crucible.redaction``), then cut
    at ``CONTENT_MAX`` with a mark of how much was left out."""
    if secrets is not None:
        for name in secrets.names():
            value = secrets.get(name)
            if value:
                text = text.replace(value, REDACTED)
    text = scrub(text)
    if len(text) > CONTENT_MAX:
        text = text[:CONTENT_MAX] + f"… [{len(text) - CONTENT_MAX} more characters]"
    return text


@dataclass(frozen=True)
class TurnEnded:
    """One turn of an agent, as it ended."""

    agent: str
    gateway: str  # "" for a turn the engine started with no gateway named
    user_id: str  # whose message the turn answered ("" when nobody's)
    conversation_id: str  # the conversation's key, as the application keys it
    kind: str  # where the reply went: dm, thread, channel
    direct: bool  # only the person and the agent read it
    synthetic: bool  # a click, a command, a form, an engine-started turn
    messages: int  # how many messages the turn answered at once
    attachments: int  # how many files came with them
    outcome: str  # TurnOutcome, lower-cased: replied, acted, empty, truncated, timeout, error, stopped, not_admitted
    notice: str  # the notice code the person got, "" when none
    duration_s: float  # from the batch's arrival to the outcome
    model: str  # provider/model that answered, "" when the runtime did not say
    stop_reason: str  # the runtime's word for how the model stopped, "" when none
    tool_calls: tuple[str, ...]  # the tools the model called, in order
    truncated: bool
    usage: TokenUsage | None  # tokens and the runtime's own cost estimate, when it reported them
    # The turn's own id — what every event of the turn (``ToolCalled``,
    # ``ModelCalled``, ``CardAnswered``, ``McpCalled``) names, so a receiver
    # puts them together; the http caller's turn id where there is one.
    turn_id: str = ""
    started_at: str = ""  # when the batch arrived, ISO 8601 UTC
    # The turn this one was opened by, when another agent's turn handed it the
    # task (``delegate``, ``ask_agent``); "" for a turn a person or a timer began.
    parent_turn_id: str = ""
    # With ``CONTENT_TEXT`` only: what the turn was asked (the messages' text,
    # scrubbed and cut) and what the agent answered; "" otherwise.
    input_text: str = ""
    output_text: str = ""


@dataclass(frozen=True)
class ToolCalled:
    """One call of a tool through the tool server, however it ended."""

    agent: str
    tool: str
    conversation_id: str  # the conversation's key; "" when the call named no known session
    user_id: str  # whose turn it was ("" when unknown)
    gateway: str  # the gateway the conversation is on ("" when unknown)
    outcome: str  # ok, error, crashed, unauthorized, unknown_tool, not_allowed, no_session,
    # not_in_conversation, not_through_gateway, unconfirmable, not_asked, cannot_run, denied,
    # unanswered, no_approver, abandoned, not_read_only
    duration_s: float
    confirmed: bool  # the tool is one a person confirms
    turn_id: str = ""  # the turn the call was made in ("" when it named no known turn)
    started_at: str = ""  # when the call arrived, ISO 8601 UTC
    parent_turn_id: str = ""  # the asker's turn, when the turn is a task's (as on ``TurnEnded``)
    args: str = ""  # with ``CONTENT_TEXT`` only: the call's arguments as compact JSON, scrubbed and cut
    # The engine's id for this call — its own, not the runtime's ``call_id`` of
    # ``ToolStarted`` — and for a call another tool made (a program's) the id
    # of that tool's call; "" for a call the model made.
    engine_call_id: str = ""
    parent_engine_call_id: str = ""


@dataclass(frozen=True)
class ModelCalled:
    """One request to the model and its answer, within a turn — a turn that
    calls tools has several. What that one cost, as the runtime reports it
    per answer (None when it does not), and how it stopped."""

    agent: str
    turn_id: str
    conversation_id: str
    user_id: str
    gateway: str
    index: int  # the answer's number in the turn, from 0
    model: str  # provider/model that answered, "" when the runtime did not say
    usage: TokenUsage | None
    stop_reason: str
    duration_s: float
    started_at: str  # ISO 8601 UTC
    parent_turn_id: str = ""  # the asker's turn, when the turn is a task's
    # What the model was called with: the platform's key, or a person's
    # connected account (``connection:<provider>``, ``CREDENTIAL_*``) — whose
    # spend the answer is.
    credential: str = CREDENTIAL_PLATFORM


@dataclass(frozen=True)
class CardAnswered:
    """A confirmation asked for a tool call, and how it ended."""

    agent: str
    tool: str
    # How it ended: reused_grant (a window, or one call granted ahead, let it
    # run), allowed_once, allowed_for, denied, unanswered, no_approver,
    # nobody_waits, abandoned.
    outcome: str
    wait_s: float  # how long the call waited on people
    grant_s: int  # the window opened, when one was
    turn_id: str = ""  # the turn whose call was asked about
    parent_turn_id: str = ""  # the asker's turn, when the turn is a task's
    # The names of the card's inputs (``ports.card_inputs``) on a yes — every
    # field the card asked with, changed or not; empty otherwise. Never what
    # was chosen.
    input_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnswerJudged:
    """An answer the application judged before it was posted
    (``ports.answer_judge``), one per writing: passed, revised, withheld —
    ``withheld`` too on the writing after which the rewrites ran out, one that
    said nothing, and one the judge failed on."""

    agent: str
    outcome: str
    rewrite: int  # which writing of the answer it was, 0 for the first
    turn_id: str = ""


@dataclass(frozen=True)
class McpCalled:
    """One call of an MCP server's tool by the engine."""

    server: str
    tool: str  # the server's own name for it
    agent: str
    outcome: str  # ok, is_error, unreachable, unanswered, refused, token_refused, protocol, unsupported,
    # no_file, file_gone, file_changed, file_type, not_connected, not_direct, no_provider, provider_unavailable
    duration_s: float
    file_bytes: int  # a person's file sent with the call, in bytes (0 for none)
    turn_id: str = ""  # the turn the call was made in
    parent_turn_id: str = ""  # the asker's turn, when the turn is a task's


@dataclass(frozen=True)
class McpChecked:
    """One server's tools compared with their snapshot."""

    server: str
    result: str  # connected, unreachable, withdrawn, refreshed, restored, unpinned


@dataclass(frozen=True)
class TaskRan:
    """One occurrence of a scheduled task, as it finished."""

    agent: str
    task: str
    outcome: str  # the run's status word (store.base.RUN_STATUSES): ok, empty, timeout, error, deadline, no_agent, …
    duration_s: float


@dataclass(frozen=True)
class ConnectionChanged:
    """A person's connected account moved: as the connections audit says it."""

    provider: str
    event: str  # connect_start, connect, sign_in, refresh, forget, disconnect, move, grant
    result: str  # ok, unavailable, rejected, not_connected, revoke_failed; on a connect also the link's
    # word: expired, foreign, denied, account_refused


@dataclass(frozen=True)
class McpGrantChanged:
    """A client's standing at the MCP gateway's authorization server moved: as
    the server's audit says it."""

    client: str
    event: str  # authorize, sign_in, consent, token, refresh, revoke
    result: str  # ok, denied, refused, reused, expired, ended, unavailable, unknown_client, unknown_redirect, invalid


@dataclass(frozen=True)
class BudgetHit:
    """A turn was not admitted for the agent's daily budget (``AgentSpec.budget``)."""

    agent: str
    user_id: str  # whose turn ("" when nobody's)
    rule: str  # the budget key that was hit: tokens_per_day, usd_per_day_per_person, …
    spent: float  # what had been spent when the rule was applied, in the rule's unit
    limit: float


@dataclass(frozen=True)
class EngineState:
    """How the engine stands, told on a timer: what a gauge reads, where the
    other events are what a counter sums."""

    agents: int  # agents running in this process
    sessions_alive: int  # runtime sessions with a process
    sessions_busy: int  # of them, with a turn in flight
    capacity: int  # how many the runtime admits at once
    turns_waiting: int  # turns waiting for a slot
    http_turns_active: int  # turns in flight on the http gateway (0 without one)


TelemetryEvent = (
    TurnEnded | ToolCalled | ModelCalled | CardAnswered | AnswerJudged | McpCalled | McpChecked | TaskRan | ConnectionChanged | BudgetHit
    | EngineState | McpGrantChanged
)


class Telemetry(Protocol):
    """Where the events go. ``record`` must not raise and must not block: the
    engine calls it on the turn's own path."""

    def record(self, event: TelemetryEvent) -> None: ...


class Telemetries:
    """Several receivers as one: every event goes to each, and one that raises
    costs the others nothing (it is logged). A composite in the port, as
    ``ChainedCaptions`` is in the agent port: the one way to hold several
    receivers, defined once beside the protocol they satisfy."""

    def __init__(self, *receivers: Telemetry) -> None:
        self._receivers = receivers

    def record(self, event: TelemetryEvent) -> None:
        for receiver in self._receivers:
            try:
                receiver.record(event)
            except Exception:  # noqa: BLE001 - telemetry must never cost the turn
                logger.warning("a telemetry receiver failed to record %s", type(event).__name__, exc_info=True)
