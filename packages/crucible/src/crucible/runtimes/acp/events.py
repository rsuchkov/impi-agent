"""One prompt in flight on an ACP session, and what its updates mean to the port.

The adapter reports a turn as session updates — text as the model writes it, a
tool call starting and ending, usage — and ends it with the prompt's response.
``PromptTurn`` gathers those into the ``AcpResult`` the port reads, reporting
the port's events on the way: text written before a tool call is progress, not
the answer; a call is ``ToolStarted``/``ToolFinished`` by the engine's name for
the tool; the model's spend is one ``ModelCallEnded`` when the turn ends, since
ACP has no boundary between the model's calls within a turn.
"""

import asyncio
import inspect
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from crucible.ports.agent.events import (
    Answered,
    MessageRead,
    ModelCallEnded,
    TextProgress,
    ToolFinished,
    ToolStarted,
)
from crucible.ports.agent.runtime import EventCallback, TokenUsage
from crucible.runtimes.acp.permissions import tool_name

logger = logging.getLogger(__name__)

# The adapter's words for how a prompt ended.
STOP_END_TURN = "end_turn"
STOP_MAX_TOKENS = "max_tokens"
STOP_CANCELLED = "cancelled"
STOP_REFUSAL = "refusal"

UPDATE_MESSAGE = "agent_message_chunk"
UPDATE_THOUGHT = "agent_thought_chunk"
UPDATE_USER_MESSAGE = "user_message_chunk"
UPDATE_TOOL_CALL = "tool_call"
UPDATE_TOOL_CALL_UPDATE = "tool_call_update"
UPDATE_USAGE = "usage_update"
CALL_ENDED = ("completed", "failed")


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

    def __init__(self, on_event: EventCallback | None = None) -> None:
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
        self.last_event_at = asyncio.get_running_loop().time()
        self.wrapped_up = False
        # Messages put to the turn and not yet seen read by the model; and
        # whether an answer already went out before one was read.
        self.steers: list[str] = []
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

    async def take(self, update: Mapping[str, Any]) -> None:
        """One session update of this turn's, as a dict by the wire's names."""
        self.last_event_at = asyncio.get_running_loop().time()
        kind = update.get("sessionUpdate")
        if kind == UPDATE_MESSAGE:
            text = _text_of(update.get("content"))
            if text:
                self.text_parts.append(text)
        elif kind == UPDATE_USER_MESSAGE:
            read = _text_of(update.get("content"))
            if read in self.steers:
                # The model picked up a message put to the turn: what it had
                # written before is its answer to what came before.
                self.steers.remove(read)
                written = "".join(self.text_parts).strip()
                self.text_parts.clear()
                if written:
                    self.answered_before = True
                    await self.notify(Answered(written))
                self.wrapped_up = False
                await self.notify(MessageRead(read))
        elif kind == UPDATE_TOOL_CALL:
            call_id = str(update.get("toolCallId") or "")
            name = tool_name(update)
            remark = "".join(self.text_parts).strip()
            self.text_parts.clear()
            if remark:
                # Text written before a call is a remark on the way, not the answer.
                await self.notify(TextProgress(remark))
            self.tool_started[call_id] = (name, asyncio.get_running_loop().time())
            self.tool_calls.append(name)
            raw = update.get("rawInput")
            await self.notify(ToolStarted(call_id=call_id, tool=name, args=dict(raw) if isinstance(raw, Mapping) else {}))
        elif kind == UPDATE_TOOL_CALL_UPDATE:
            call_id = str(update.get("toolCallId") or "")
            if update.get("status") in CALL_ENDED and call_id in self.tool_started:
                name, began = self.tool_started.pop(call_id)
                await self.notify(ToolFinished(
                    call_id=call_id, tool=name, is_error=update.get("status") == "failed",
                    duration_s=asyncio.get_running_loop().time() - began,
                ))
        elif kind == UPDATE_USAGE:
            meta = update.get("_meta") or {}
            model = meta.get("_claude/model") if isinstance(meta, Mapping) else None
            if model:
                self.model = str(model)
            cost = update.get("cost")
            if isinstance(cost, Mapping) and cost.get("amount") is not None:
                self.cost_usd = float(cost["amount"])
        # A thought, a plan, a mode change: a sign of life, nothing to keep.

    def finish(self, response: Mapping[str, Any]) -> AcpResult:
        """The result, from the prompt's response (a dict by the wire's names)."""
        stop = response.get("stopReason")
        stop_reason = str(stop) if stop else None
        usage = _usage_of(response.get("usage"), cost_usd=self.cost_usd)
        meta = response.get("_meta") or {}
        model = self.model or _model_of(meta)
        text = "".join(self.text_parts).strip()
        return AcpResult(
            text=text,
            tool_calls=list(self.tool_calls),
            duration_s=asyncio.get_running_loop().time() - self.started,
            stop_reason=stop_reason,
            model=model,
            truncated=stop_reason == STOP_MAX_TOKENS,
            usage=usage,
            unread=tuple(self.steers),
        )

    def model_call_ended(self, result: AcpResult) -> ModelCallEnded:
        """The turn's one ``ModelCallEnded``: the adapter draws no line between
        the model's calls, so the whole turn is reported as one."""
        return ModelCallEnded(
            index=1, model=result.model, usage=result.usage, stop_reason=result.stop_reason or "",
            duration_s=result.duration_s,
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


def _model_of(meta: Any) -> str:
    """The model from the prompt response's ``_meta.quota.model_usage``, when
    the adapter accounts the turn that way."""
    if not isinstance(meta, Mapping):
        return ""
    quota = meta.get("quota")
    used = quota.get("model_usage") if isinstance(quota, Mapping) else None
    if isinstance(used, list) and used and isinstance(used[0], Mapping):
        return str(used[0].get("model") or "")
    return ""
