# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""One prompt in flight on an ACP session, and what its updates mean to the port.

The adapter reports a turn as session updates — text as the model writes it, a
tool call starting and ending, usage — and ends it with the prompt's response.
``PromptTurn`` gathers those into the ``AcpResult`` the port reads, reporting
the port's events on the way: text written before a tool call is progress, not
the answer; a call is ``ToolStarted``/``ToolFinished`` by the engine's name for
the tool; the model's spend is one ``ModelCallEnded`` when the turn ends, since
ACP has no boundary between the model's calls within a turn.

Asked for deltas (``Deltas``), the turn also reports each piece of text
(``agent_message_chunk``) as a ``TextDelta`` and each piece of reasoning
(``agent_thought_chunk``) as a ``ThoughtDelta`` the moment it comes, under an
id of the driver's for the stretch it belongs to — a new one after each call
and each new message of the adapter's. Asked nothing, it reports neither.

A call of a built-in tool says what kind of call it is, the adapter's title
for it and the files it names (``ToolStarted.kind``/``title``/``locations``,
the protocol's kinds put in the port's words), and the model's plan, where the
adapter keeps one, is a ``PlanUpdated``. Asked for tool output, what a built-in
call's updates carry — the text it returned, a change to a file, what a command
printed — goes out as ``ToolOutput``, each piece once; a call of the engine's
own tools never does.

A message put to the turn (steering) is not echoed back: the model answers it
in a message of its own after the one it was writing, which the adapter names
by a new ``messageId`` — the moment it is read, and what the model wrote before
it is its answer to what came before.
"""

import asyncio
import inspect
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from crucible.ports.agent.confirmation import FileChange
from crucible.ports.agent.events import (
    OUTPUT_DIFF,
    OUTPUT_TERMINAL,
    OUTPUT_TEXT,
    TOOL_KIND_EXECUTE,
    TOOL_KIND_OTHER,
    TOOL_KINDS,
    Answered,
    MessageRead,
    ModelCallEnded,
    PlanEntry,
    PlanUpdated,
    TextProgress,
    ToolFinished,
    ToolOutput,
    ToolStarted,
)
from crucible.ports.agent.runtime import NO_DELTAS, Deltas, EventCallback, TokenUsage
from crucible.ports.agent.session_control import (
    CommandsAvailable,
    RuntimeCommand,
    SessionMode,
    SessionModes,
)
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.permissions import is_engine_tool, tool_name
from crucible.runtimes.common.deltas import DeltaStretches

logger = logging.getLogger(__name__)

# The adapter's words for how a prompt ended.
STOP_END_TURN = "end_turn"
STOP_MAX_TOKENS = "max_tokens"
STOP_CANCELLED = "cancelled"
STOP_REFUSAL = "refusal"

UPDATE_MESSAGE = "agent_message_chunk"
UPDATE_THOUGHT = "agent_thought_chunk"
UPDATE_TOOL_CALL = "tool_call"
UPDATE_TOOL_CALL_UPDATE = "tool_call_update"
UPDATE_USAGE = "usage_update"
UPDATE_PLAN = "plan"
# The session's mode changed, and the adapter's own commands: about the
# session, not the turn — they come between turns as well.
UPDATE_CURRENT_MODE = "current_mode_update"
UPDATE_COMMANDS = "available_commands_update"
CALL_ENDED = ("completed", "failed")
# The protocol's content of a call: a block of content (text), a change to a
# file, a terminal the client runs (never here: the engine offers none).
CONTENT_BLOCK = "content"
CONTENT_DIFF = "diff"


def call_kind(kind: Any) -> str:
    """The port's word for the protocol's kind of a call: the same word where
    the port has it, ``other`` for the rest (thinking, a mode switch), "" when
    the call names none."""
    if not kind:
        return ""
    return str(kind) if kind in TOOL_KINDS else TOOL_KIND_OTHER


def call_locations(call: Mapping[str, Any]) -> tuple[str, ...]:
    """The paths a call names (its ``locations``), in order, each once."""
    locations = call.get("locations")
    if not isinstance(locations, list):
        return ()
    paths = [str(item["path"]) for item in locations if isinstance(item, Mapping) and isinstance(item.get("path"), str) and item["path"]]
    return tuple(dict.fromkeys(paths))


def modes_of(raw: Any) -> SessionModes | None:
    """The modes a session's ``modes`` (on ``session/new``, ``load``,
    ``resume``) says it has, in the port's shape; None when it says none."""
    if not isinstance(raw, Mapping) or not raw.get("currentModeId"):
        return None
    offered = raw.get("availableModes")
    available = tuple(
        SessionMode(id=str(mode["id"]), name=str(mode.get("name") or ""), description=str(mode.get("description") or ""))
        for mode in (offered if isinstance(offered, list) else ())
        if isinstance(mode, Mapping) and mode.get("id")
    )
    return SessionModes(current=str(raw["currentModeId"]), available=available)


def commands_of(raw: Any) -> CommandsAvailable:
    """The commands an ``available_commands_update`` lists, in the port's shape."""
    commands: list[RuntimeCommand] = []
    for command in raw if isinstance(raw, list) else ():
        if not isinstance(command, Mapping) or not command.get("name"):
            continue
        given = command.get("input")
        hint = given.get("hint") if isinstance(given, Mapping) else None
        commands.append(RuntimeCommand(
            name=str(command["name"]), description=str(command.get("description") or ""), input_hint=str(hint or ""),
        ))
    return CommandsAvailable(tuple(commands))


@dataclass
class AcpResult:
    """What one prompt came to (an ``AgentResult``)."""

    text: str
    tool_calls: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    stop_reason: str | None = None
    # The model that answered, as the adapter named it; "" when it did not.
    model: str = ""
    # The run ended on the model's length limit: the text stops where it fell.
    truncated: bool = False
    # Tokens and the adapter's own cost estimate for the turn; None when it
    # reported none.
    usage: TokenUsage | None = None
    # Messages put to the turn (``steer``) that the model never read.
    unread: tuple[str, ...] = ()


class PromptTurn:
    """Mutable accumulator for one in-flight prompt — and what the shared
    limits loop reads of it (``TurnProgress``)."""

    def __init__(
        self, adapter: Adapter, on_event: EventCallback | None = None, *, deltas: Deltas = NO_DELTAS,
    ) -> None:
        self._adapter = adapter
        # Which pieces go out as they come, under the stretch they belong to
        # (a call or a new message of the adapter's ends both).
        self.stretches = DeltaStretches(deltas)
        self.future: asyncio.Future[AcpResult] = asyncio.get_running_loop().create_future()
        self.text_parts: list[str] = []
        self.tool_calls: list[str] = []
        # Not told by the adapter until the turn ends, so the budget rule of
        # the limits loop never fires here (a profile with one is refused).
        self.tokens_used = 0
        self.budget_told = False
        self.on_event = on_event
        # When each in-flight tool call began, by its id, with the engine's
        # name for it — the driver measures duration itself.
        self.tool_started: dict[str, tuple[str, float]] = {}
        # The built-in calls of the turn, by id: the engine's name for each
        # and its kind — whose output may go out when asked — and the pieces
        # of output already sent for each, so a piece repeated by a later
        # update goes once.
        self.builtin_calls: dict[str, tuple[str, str]] = {}
        self.outputs_sent: dict[str, set[tuple[Any, ...]]] = {}
        self.last_event_at = asyncio.get_running_loop().time()
        self.wrapped_up = False
        # Messages put to the turn and not yet read by the model, the message
        # it was writing when the first of them was put (the adapter's id for
        # it, "" before the model has begun one), and whether an answer
        # already went out before one was read.
        self.steers: list[str] = []
        self.message_id = ""
        self.steered_during = ""
        self.answered_before = False
        self.model = ""
        self.cost_usd = 0.0
        self.started = asyncio.get_running_loop().time()

    @property
    def tool_running(self) -> bool:
        return bool(self.tool_started)

    async def notify(self, event: Any) -> None:
        if self.on_event is None:
            return
        try:
            out = self.on_event(event)
            if inspect.isawaitable(out):
                await out
        except Exception:
            logger.exception("event callback failed for %s", type(event).__name__)

    def steer_sent(self, text: str) -> None:
        """A message is being put to the turn — noted before it is sent, since
        the model may start on it before the adapter's answer comes back."""
        if not self.steers:
            self.steered_during = self.message_id
        self.steers.append(text)

    def steer_refused(self, text: str) -> None:
        if text in self.steers:
            self.steers.remove(text)

    async def _read_steers(self) -> None:
        """The model has read the messages put to the turn: what it had
        written before is its answer to what came before."""
        written = "".join(self.text_parts).strip()
        self.text_parts.clear()
        if written:
            self.answered_before = True
            await self.notify(Answered(written))
        self.wrapped_up = False
        read, self.steers = self.steers, []
        for text in read:
            await self.notify(MessageRead(text))

    async def take(self, update: Mapping[str, Any]) -> None:
        """One session update of this turn's, as a dict by the wire's names."""
        self.last_event_at = asyncio.get_running_loop().time()
        kind = update.get("sessionUpdate")
        if kind in (UPDATE_MESSAGE, UPDATE_THOUGHT):
            message_id = str(update.get("messageId") or "")
            if message_id:
                if self.steers and message_id != self.steered_during:
                    await self._read_steers()
                if message_id != self.message_id:
                    self.stretches.end()
                self.message_id = message_id
        if kind == UPDATE_MESSAGE:
            text = _text_of(update.get("content"))
            if text:
                self.text_parts.append(text)
                if (delta := self.stretches.text(text)) is not None:
                    await self.notify(delta)
        elif kind == UPDATE_THOUGHT:
            if (thought := self.stretches.thought(_text_of(update.get("content")))) is not None:
                await self.notify(thought)
        elif kind == UPDATE_TOOL_CALL:
            self.stretches.end()
            if self.steers:
                # A call begun after a message was put to the turn: the model
                # is past the point of reading it.
                await self._read_steers()
            call_id = str(update.get("toolCallId") or "")
            name = tool_name(update, self._adapter)
            remark = "".join(self.text_parts).strip()
            self.text_parts.clear()
            if remark:
                # Text written before a call is a remark on the way, not the answer.
                await self.notify(TextProgress(remark))
            self.tool_started[call_id] = (name, asyncio.get_running_loop().time())
            self.tool_calls.append(name)
            raw = update.get("rawInput")
            args = dict(raw) if isinstance(raw, Mapping) else {}
            if is_engine_tool(update, self._adapter):
                await self.notify(ToolStarted(call_id=call_id, tool=name, args=args))
            else:
                self.builtin_calls[call_id] = (name, call_kind(update.get("kind")))
                await self.notify(ToolStarted(
                    call_id=call_id, tool=name, args=args, kind=call_kind(update.get("kind")),
                    title=str(update.get("title") or ""), locations=call_locations(update),
                ))
                await self._send_outputs(call_id, update)
            # A call can arrive already over (a tool server that failed to
            # start is announced as a failed call): it ends where it began.
            await self._end_call(call_id, update.get("status"))
        elif kind == UPDATE_TOOL_CALL_UPDATE:
            call_id = str(update.get("toolCallId") or "")
            await self._send_outputs(call_id, update)
            await self._end_call(call_id, update.get("status"))
        elif kind == UPDATE_PLAN:
            await self.notify(PlanUpdated(_plan_entries(update.get("entries"))))
        elif kind == UPDATE_USAGE:
            model = self._adapter.model_named(update.get("_meta"))
            if model:
                self.model = model
            cost = update.get("cost")
            if isinstance(cost, Mapping) and cost.get("amount") is not None:
                self.cost_usd = float(cost["amount"])
        # A thought, a mode change: a sign of life, nothing to keep.

    async def _send_outputs(self, call_id: str, update: Mapping[str, Any]) -> None:
        """What a built-in call's update carries, as ``ToolOutput`` — when the
        turn asked for tool output — each piece once: the content the update
        lists, else its raw output. A call of the engine's tools (not among
        the built-in calls) sends none."""
        if not self.stretches.asked.tool_output or call_id not in self.builtin_calls:
            return
        name, kind = self.builtin_calls[call_id]
        text_form = OUTPUT_TERMINAL if kind == TOOL_KIND_EXECUTE else OUTPUT_TEXT
        pieces = _content_outputs(call_id, name, update.get("content"), text_form)
        if not pieces and update.get("rawOutput") is not None:
            text = _raw_output_text(update.get("rawOutput"))
            pieces = [ToolOutput(call_id=call_id, tool=name, form=text_form, text=text)] if text else []
        sent = self.outputs_sent.setdefault(call_id, set())
        for piece in pieces:
            key = (piece.form, piece.text, piece.path, piece.old, piece.new)
            if key not in sent:
                sent.add(key)
                await self.notify(piece)

    async def _end_call(self, call_id: str, status: Any) -> None:
        if status not in CALL_ENDED or call_id not in self.tool_started:
            return
        name, began = self.tool_started.pop(call_id)
        await self.notify(ToolFinished(
            call_id=call_id, tool=name, is_error=status == "failed",
            duration_s=asyncio.get_running_loop().time() - began,
        ))

    def finish(self, response: Mapping[str, Any]) -> AcpResult:
        """The result, from the prompt's response (a dict by the wire's names)."""
        stop = response.get("stopReason")
        stop_reason = str(stop) if stop else None
        usage = _usage_of(response.get("usage"), cost_usd=self.cost_usd)
        model = self.model or self._adapter.model_named(response.get("_meta"))
        text = "".join(self.text_parts).strip()
        return AcpResult(
            text=text,
            tool_calls=list(self.tool_calls),
            duration_s=asyncio.get_running_loop().time() - self.started,
            stop_reason=stop_reason,
            model=model,
            truncated=stop_reason == STOP_MAX_TOKENS,
            usage=usage,
            # The adapter settles a steered turn once the model has answered
            # what was put to it; only a cancelled turn leaves any unread.
            unread=tuple(self.steers) if stop_reason == STOP_CANCELLED else (),
        )

    def model_call_ended(self, result: AcpResult) -> ModelCallEnded:
        """The turn's one ``ModelCallEnded``: the adapter draws no line between
        the model's calls, so the whole turn is reported as one."""
        return ModelCallEnded(
            index=1, model=result.model, usage=result.usage, stop_reason=result.stop_reason or "",
            duration_s=result.duration_s,
        )


def call_changes(content: Any) -> tuple[FileChange, ...]:
    """The changes to files a call's content shows (its ``diff`` items), in
    order: ``oldText`` replaced by ``newText`` in ``path``, no ``oldText`` for
    a file written whole. Not every file a call changes need have one — an
    adapter may leave out a diff too large or that it could not read, and the
    source of a move — so its ``locations`` name more."""
    if not isinstance(content, list):
        return ()
    return tuple(
        FileChange(
            path=item["path"], old=item["oldText"] if isinstance(item.get("oldText"), str) else None,
            new=str(item.get("newText") or ""),
        )
        for item in content
        if isinstance(item, Mapping) and item.get("type") == CONTENT_DIFF and isinstance(item.get("path"), str)
    )


def _content_outputs(call_id: str, name: str, content: Any, text_form: str) -> list[ToolOutput]:
    """The pieces of a call's content: changes to files, then text blocks (as
    ``text_form``); a terminal (which the engine never offers) is left out."""
    if not isinstance(content, list):
        return []
    pieces = [
        ToolOutput(call_id=call_id, tool=name, form=OUTPUT_DIFF, path=change.path, old=change.old, new=change.new)
        for change in call_changes(content)
    ]
    pieces += [
        ToolOutput(call_id=call_id, tool=name, form=text_form, text=text)
        for item in content
        if isinstance(item, Mapping) and item.get("type") == CONTENT_BLOCK and (text := _text_of(item.get("content")))
    ]
    return pieces


def _raw_output_text(raw: Any) -> str:
    """A call's raw output as text: a string, text blocks joined, or what a
    command printed (``stdout``/``output``); "" for any other shape."""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return "".join(_text_of(block) for block in raw)
    if isinstance(raw, Mapping):
        for key in ("stdout", "output"):
            if isinstance(raw.get(key), str):
                return raw[key]
    return ""


def _plan_entries(entries: Any) -> tuple[PlanEntry, ...]:
    if not isinstance(entries, list):
        return ()
    return tuple(
        PlanEntry(
            content=str(entry.get("content") or ""), status=str(entry.get("status") or ""),
            priority=str(entry.get("priority") or ""),
        )
        for entry in entries if isinstance(entry, Mapping)
    )


def _text_of(content: Any) -> str:
    if isinstance(content, Mapping) and content.get("type") == "text":
        return str(content.get("text") or "")
    return ""


def _usage_of(usage: Any, *, cost_usd: float) -> TokenUsage | None:
    if not isinstance(usage, Mapping):
        return TokenUsage(cost_usd=cost_usd) if cost_usd else None
    def count(key: str) -> int:
        value = usage.get(key)
        return int(value) if isinstance(value, (int, float)) else 0
    return TokenUsage(
        input=count("inputTokens"), output=count("outputTokens"),
        cache_read=count("cachedReadTokens"), cache_write=count("cachedWriteTokens"),
        total=count("totalTokens") or count("inputTokens") + count("outputTokens"),
        cost_usd=cost_usd,
    )
