"""PiRpcSession: one conversation backed by a single pi RPC process."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from crucible.confinement import ProcessScope
from crucible.ports.agent.events import (
    Answered,
    MessageRead,
    ModelCallEnded,
    TextProgress,
    ToolFinished,
    ToolStarted,
)
from crucible.ports.agent.runtime import (
    BUDGET_NOTE,
    WRAP_UP_NOTE,
    AgentEvent,
    PromptImage,
    TokenUsage,
)
from crucible.ports.agent.ui import UiBridge, UiOutcome, UiRequest
from crucible.runtimes.pi import protocol
from crucible.runtimes.pi.errors import (
    PiOverBudget,
    PiProcessError,
    PiProtocolError,
    PiStalled,
    PiTimeout,
)
from crucible.runtimes.pi.protocol import PiEvent, unproxied_ref
from crucible.runtimes.pi.transport import PiTransport

logger = logging.getLogger(__name__)

# What a listener receives: the driver's own events as they are, and tool
# activity translated into the port's neutral shape.
EventCallback = Callable[[AgentEvent], Awaitable[None] | None]

# extension_ui_request methods that expect a response; the rest are fire-and-forget.
_INTERACTIVE_UI_METHODS = frozenset({"select", "confirm", "input", "editor"})
# How often the turn-wait loop re-checks the deadline (also how fast it notices a
# UI wait starting/ending). Small enough to be responsive, large enough to be cheap.
_TURN_POLL_INTERVAL = 0.5
# The runtime's stop reason for a run that hit the model's output limit.
STOP_LENGTH = "length"


# How far past its token budget a turn may go once told to round off: room
# for the answer the note asked for, not for more calls.
BUDGET_STOP_FACTOR = 1.25


class _OverBudget(Exception):
    """The turn spent past its budget and the room to round off."""


class _Stalled(Exception):
    """Raised inside ``_await_turn`` when the idle watchdog fires; becomes a
    ``PiStalled`` once the turn has been aborted."""


@dataclass
class PiResult:
    """Outcome of a single prompt/follow_up turn."""

    text: str = ""
    tool_calls: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    stop_reason: str | None = None
    # The model that gave the answer, as provider/model — another than the
    # agent's own when the turn moved on to a fallback. "" when not reported.
    model: str = ""
    # The run ended on the model's length limit (``stop_reason == "length"``):
    # the text stops where the limit fell, or is missing because the limit went on what came
    # before it.
    truncated: bool = False
    # Tokens and pi's own cost estimate, summed over the run's answers; None
    # when pi reported none.
    usage: TokenUsage | None = None
    # Messages put to the turn (``steer``) that the model never read: the run
    # ended first. Taken out of pi's queue, so the next prompt does not carry
    # them; whoever put them decides what to do.
    unread: tuple[str, ...] = ()


class _Turn:
    """Mutable accumulator for one in-flight prompt turn."""

    def __init__(self, command_id: str, on_event: EventCallback | None = None) -> None:
        self.command_id = command_id
        self.future: asyncio.Future[PiResult] = asyncio.get_running_loop().create_future()
        self.text_parts: list[str] = []
        # What the model said and then went on from, one remark per batch of
        # tool calls — reported as it happens, kept so a turn that ends in
        # silence after its last call can fall back to the last remark.
        self.progress: list[str] = []
        self.tool_calls: list[str] = []
        # What the model has spent so far this turn, as each of its messages
        # ends; told once to round off when it passes the budget.
        self.tokens_used = 0
        self.budget_told = False
        # The model's answers so far, and when the one in progress began
        # (``turn_start``), for ``ModelCallEnded`` on its ``turn_end``.
        self.answers = 0
        self.answer_started: float | None = None
        # This turn's listener. Bound here, not on the session: a conversation
        # has many turns and each caller wants its own events, so a callback
        # that lived as long as the process would go on reporting to whoever
        # started the first turn.
        self.on_event = on_event
        # Set when THIS session sent the runtime an abort for the turn. Only
        # then is an error worded as an abort read as the cancel it is: the
        # same words come from any aborted request — a provider timeout, a
        # dropped connection — and those are failures.
        self.abort_requested = False
        # When each in-flight tool call began, by its id — the driver measures
        # duration itself because the wire carries none.
        self.tool_started: dict[str, float] = {}
        # The last run's end, held until the runtime settles: after it the
        # runtime may still recover an overflowed context or retry a
        # compaction, and that run's end is the one that answers.
        self.last_agent_end: PiEvent | None = None
        # The last moment the process said anything for this turn, by the
        # loop's clock — what the idle watchdog measures from.
        self.last_event_at = asyncio.get_running_loop().time()
        # The wrap-up note went: after it the turn runs out on its own. A
        # message read mid-turn asks for it again — at once, when the turn is
        # already past its wrap-up time, since what joined still wants an answer.
        self.wrapped_up = False
        # Messages put to the turn and not yet read by the model, as sent; and
        # whether an answer already went out before one of them was read — the
        # run's messages then hold text that is not this result's.
        self.steers: list[str] = []
        self.answered_before = False


class PiRpcSession:
    """Owns a pi process and exchanges JSONL prompts/events with it.

    One session = one conversation. Only one turn runs at a time; the runtime
    serializes concurrent messages on the same conversation.

    After a timeout the session is POISONED: a late agent_settled from the
    aborted turn could otherwise complete the next turn, so every subsequent
    turn is refused and the owner must discard the session.
    """

    def __init__(
        self,
        transport: PiTransport,
        *,
        allowed_ui_tools: frozenset[str] = frozenset(),
        on_event: EventCallback | None = None,
        ui_bridge: UiBridge | None = None,
        session_id: str = "",
        proof_session_id: str = "",
        process_scope: ProcessScope | None = None,
    ) -> None:
        self._transport = transport
        # The id this process proves itself under to the tool server: the
        # session's, or a one-off for a memoryless run. Revoked when it closes.
        self.proof_session_id = proof_session_id
        # The paths the application handed this process (None = unconfined).
        # Handed back when it closes.
        self.process_scope = process_scope
        self._allowed_ui_tools = allowed_ui_tools
        self._on_event = on_event
        # When set, interactive UI requests are routed to a human via the bridge
        # instead of being auto-rejected; session_id tells the bridge which
        # conversation to ask. Without a bridge the auto-reject backstop applies.
        self._ui_bridge = ui_bridge
        self._session_id = session_id

        self._turn: _Turn | None = None
        self._sends: set[asyncio.Task[None]] = set()  # commands sent as a turn ends, held until done
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False
        self._poisoned = False
        # Wall-clock spent waiting on a human this turn; the turn timeout excludes
        # it so a slow approver never poisons the session. _ui_wait_started is the
        # start of the outermost in-flight wait (None when nobody is waiting);
        # _ui_wait_depth counts the waits nested inside it, since the bridge and
        # the tool server may both be holding for a person at once.
        self._ui_wait_started: float | None = None
        self._ui_wait_depth = 0
        self._ui_wait_total = 0.0

    @property
    def busy(self) -> bool:
        """True while a turn is in flight (the reaper must not close us)."""
        return self._turn is not None

    @contextlib.asynccontextmanager
    async def pause_clock(self) -> AsyncGenerator[None]:
        """Exclude the time inside from the turn's timeout: a human is being
        waited on. Reentrant — overlapping waits are counted once, for as long
        as any of them is open."""
        loop = asyncio.get_running_loop()
        if self._ui_wait_depth == 0:
            self._ui_wait_started = loop.time()
        self._ui_wait_depth += 1
        try:
            yield
        finally:
            self._ui_wait_depth -= 1
            if self._ui_wait_depth == 0 and self._ui_wait_started is not None:
                self._ui_wait_total += loop.time() - self._ui_wait_started
                self._ui_wait_started = None

    def start(self) -> None:
        """Begin draining stdout. Call once, before the first prompt."""
        if self._reader_task is None:
            self._reader_task = asyncio.ensure_future(self._read_loop())

    async def prompt(
        self, message: str, *, timeout: float, images: Sequence[PromptImage] = (),
        on_event: EventCallback | None = None, idle_timeout: float = 0.0,
        wrap_up_after: float = 0.0, tokens_per_turn: int = 0,
    ) -> PiResult:
        return await self._run_turn(
            protocol.encode_prompt, message, timeout=timeout, images=images,
            on_event=on_event, idle_timeout=idle_timeout, wrap_up_after=wrap_up_after,
            tokens_per_turn=tokens_per_turn,
        )

    async def follow_up(
        self, message: str, *, timeout: float, images: Sequence[PromptImage] = (),
        on_event: EventCallback | None = None, idle_timeout: float = 0.0,
        wrap_up_after: float = 0.0, tokens_per_turn: int = 0,
    ) -> PiResult:
        return await self._run_turn(
            protocol.encode_follow_up, message, timeout=timeout, images=images,
            on_event=on_event, idle_timeout=idle_timeout, wrap_up_after=wrap_up_after,
            tokens_per_turn=tokens_per_turn,
        )

    async def steer(self, text: str) -> bool:
        """Put ``text`` to the turn in flight, to be read before the model's
        next call (after the tool calls in flight, or after the answer it is
        writing — the loop then goes on). False when no turn is in flight.
        pi answers the command only when it gets to it, so the answer is not
        waited for; the turn's result says what was never read (``unread``)."""
        turn = self._turn
        if turn is None or turn.future.done():
            return False
        turn.steers.append(text)
        await self._transport.send(protocol.encode_steer(text, command_id=protocol.new_command_id()))
        return True

    async def abort(self) -> None:
        if self._turn is not None:
            self._turn.abort_requested = True
        await self._transport.send(
            protocol.encode_abort(command_id=protocol.new_command_id())
        )

    async def cancel(self, *, timeout: float) -> bool:
        """Interrupt the turn in flight without poisoning the session: the
        runtime ends the turn on its own (an agent_end with what it had, then
        agent_settled), the caller gets that as the turn's result, and the next
        turn resumes. True once the turn has ended; False if the runtime did
        not end it in time — the owner then has to drop the session, since a
        late agent_settled would complete a turn that is not this one."""
        turn = self._turn
        if turn is None:
            return False
        await self._safe_abort()  # a dead process cannot be told; the wait below says so
        try:
            await asyncio.wait_for(asyncio.shield(turn.future), timeout)
        except asyncio.TimeoutError:
            return False
        except Exception:
            pass  # the turn's failure is its owner's to handle; it did end
        return True

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._transport.aclose()
        finally:
            if self._reader_task is not None:
                self._reader_task.cancel()
            if self._turn is not None and not self._turn.future.done():
                self._end_or_fail(PiProcessError("Session closed during an in-flight turn"))

    # -- internals ----------------------------------------------------------

    async def _run_turn(
        self,
        encoder: Callable[..., str],
        message: str,
        *,
        timeout: float,
        images: Sequence[PromptImage] = (),
        on_event: EventCallback | None = None,
        idle_timeout: float = 0.0,
        wrap_up_after: float = 0.0,
        tokens_per_turn: int = 0,
    ) -> PiResult:
        if self._closed:
            raise PiProcessError("Session is closed")
        if self._poisoned:
            raise PiProcessError(
                "Session is poisoned after a timeout; discard it and spawn a fresh one"
            )
        if self._turn is not None:
            raise RuntimeError("A turn is already in flight on this session")
        if self._reader_task is None:
            self.start()

        command_id = protocol.new_command_id()
        turn = _Turn(command_id, on_event)
        self._turn = turn
        # This turn's accounting starts now. A wait already open (a gate holding
        # from just before the turn began) keeps holding — it just counts from here.
        self._ui_wait_total = 0.0
        self._ui_wait_started = (
            asyncio.get_running_loop().time() if self._ui_wait_depth > 0 else None
        )
        started = asyncio.get_running_loop().time()

        try:
            await self._transport.send(
                encoder(message, command_id=command_id, images=images)
            )
            result = await self._await_turn(
                turn, timeout=timeout, idle_timeout=idle_timeout, wrap_up_after=wrap_up_after,
                tokens_per_turn=tokens_per_turn,
            )
            result.duration_s = asyncio.get_running_loop().time() - started
            return result
        except asyncio.TimeoutError:
            logger.warning("pi turn timed out after %.1fs; aborting", timeout)
            self._poisoned = True
            await self._safe_abort()
            raise PiTimeout(f"pi did not finish within {timeout:.0f}s") from None
        except _Stalled:
            logger.warning("pi reported nothing for %.1fs; aborting the stalled turn", idle_timeout)
            self._poisoned = True
            await self._safe_abort()
            raise PiStalled(f"pi reported nothing for {idle_timeout:.0f}s") from None
        except _OverBudget:
            logger.warning("pi turn spent %d tokens against a budget of %d; aborting", turn.tokens_used, tokens_per_turn)
            self._poisoned = True
            await self._safe_abort()
            raise PiOverBudget(f"the turn spent {turn.tokens_used} tokens against a budget of {tokens_per_turn}") from None
        finally:
            self._turn = None

    async def _await_turn(
        self, turn: _Turn, *, timeout: float, idle_timeout: float = 0.0, wrap_up_after: float = 0.0,
        tokens_per_turn: int = 0,
    ) -> PiResult:
        """Await the turn result, PAUSING the timeout while a human is answering a
        UI request (``_ui_wait_started`` set). Polls so it notices a UI wait
        starting or ending; a genuinely stuck turn still times out on active time
        (wall-clock minus time spent waiting on people).

        Two more clocks run beside the ceiling. The idle watchdog: a process
        that has said nothing for ``idle_timeout`` — no text, no reasoning, no
        tool activity — while no tool is running and nobody is waited on has
        hung, and the turn is stopped as stalled rather than left to run out
        the ceiling. The wrap-up: at ``wrap_up_after`` active seconds the model
        is told once, by a steering message read before its next call, to stop
        calling tools and say where things stand, so a long-working turn rounds
        off instead of being cut off. The token budget, the same way: at
        ``tokens_per_turn`` spent the model is told once to round off, and a
        quarter past it the turn is stopped as over budget."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        while True:
            if turn.future.done():
                return turn.future.result()
            if self._ui_wait_started is None:
                now = loop.time()
                active = (now - started) - self._ui_wait_total
                if active >= timeout:
                    raise asyncio.TimeoutError
                if idle_timeout and not turn.tool_started and now - turn.last_event_at >= idle_timeout:
                    raise _Stalled
                if wrap_up_after and not turn.wrapped_up and active >= wrap_up_after:
                    turn.wrapped_up = True
                    # Steered, not followed up: a follow-up waits for the agent to
                    # stop, which is exactly too late; a steer is read after the
                    # current calls and before the next model call.
                    await self._transport.send(
                        protocol.encode_steer(WRAP_UP_NOTE, command_id=protocol.new_command_id())
                    )
                if tokens_per_turn and turn.tokens_used >= tokens_per_turn * BUDGET_STOP_FACTOR:
                    raise _OverBudget
                if tokens_per_turn and not turn.budget_told and turn.tokens_used >= tokens_per_turn:
                    turn.budget_told = True
                    await self._transport.send(
                        protocol.encode_steer(BUDGET_NOTE, command_id=protocol.new_command_id())
                    )
            try:
                return await asyncio.wait_for(
                    asyncio.shield(turn.future), timeout=_TURN_POLL_INTERVAL
                )
            except asyncio.TimeoutError:
                continue  # re-evaluate: a UI wait may have started/ended

    async def _safe_abort(self) -> None:
        try:
            await self.abort()
        except Exception as exc:  # the process may already be gone
            logger.debug("abort after timeout failed: %s", exc)

    async def _read_loop(self) -> None:
        try:
            async for line in self._transport.lines():
                try:
                    event = protocol.parse_line(line)
                except PiProtocolError as exc:
                    # Log the size and both ends of the line — a truncated/unterminated
                    # line breaks near the tail, so head+tail pinpoints where.
                    logger.warning(
                        "Skipping unparseable pi line (%d chars): %s\n  head: %r\n  tail: %r",
                        len(line),
                        exc,
                        line[:200],
                        line[-300:],
                    )
                    logger.debug("Full unparseable pi line: %r", line)
                    continue
                await self._dispatch(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # transport blew up
            logger.exception("pi read loop crashed")
            self._end_or_fail(PiProcessError(await self._death_message(f"pi read loop crashed: {exc}")))
            return
        # EOF: process exited. An in-flight turn fails — with the exit code and
        # stderr tail, which carry the actual cause the bare message hides —
        # unless its run had already ended and only the settling was missed.
        self._end_or_fail(PiProcessError(await self._death_message("pi process exited unexpectedly")))

    async def _death_message(self, base: str) -> str:
        """Fold the process's exit detail (exit code + stderr tail) into a
        process-death error. Test fakes without exit_detail() pass through."""
        detail_fn = getattr(self._transport, "exit_detail", None)
        if detail_fn is None:
            return base
        try:
            detail = await detail_fn()
        except Exception:
            return base
        return f"{base} ({detail})" if detail else base

    def _end_or_fail(self, exc: Exception) -> None:
        """The process is gone: answer with the run that had ended, if one
        had — only the settling was missed — else fail with ``exc``."""
        turn = self._turn
        if turn is not None and turn.last_agent_end is not None:
            self._complete_turn(turn, turn.last_agent_end)
        else:
            self._fail_turn(exc)

    def _fail_turn(self, exc: Exception) -> None:
        turn = self._turn
        if turn is not None and not turn.future.done():
            turn.future.set_exception(exc)

    async def _dispatch(self, event: PiEvent) -> None:
        turn = self._turn
        if turn is not None:
            turn.last_event_at = asyncio.get_running_loop().time()
        if turn is not None and event.type == protocol.EV_TURN_START:
            turn.answer_started = asyncio.get_running_loop().time()
        if turn is not None and (read := protocol.user_message_text(event)) is not None and read in turn.steers:
            # The loop picked up a message put to the turn: what the model had
            # written before it is its answer to what came before, and the turn
            # goes on. The wrap-up note, if it went already, goes again for the
            # message's sake: the clock is the turn's, so past the wrap-up time
            # it goes at once and the model answers what joined briefly.
            turn.steers.remove(read)
            written = "".join(turn.text_parts).strip()
            turn.text_parts.clear()
            if written:
                turn.answered_before = True
                await self._notify(Answered(written))
            turn.wrapped_up = False
            await self._notify(MessageRead(read))
        if turn is not None and event.type == protocol.EV_TURN_END:
            turn.tokens_used += _tokens_of_message(event.raw.get("message"))
            answered = _model_call_ended(turn, event.raw.get("message"))
            if answered is not None:
                await self._notify(answered)
        if turn is not None and event.type == protocol.EV_TOOL_EXECUTION_START and turn.text_parts:
            # Text written before a call is a remark on the way, not the answer:
            # it crosses the port as progress, ahead of the call it preceded.
            remark = "".join(turn.text_parts).strip()
            turn.text_parts.clear()
            if remark:
                turn.progress.append(remark)
                await self._notify(TextProgress(remark))
        await self._notify(self._translate(event))

        if event.type == protocol.EV_EXTENSION_UI_REQUEST:
            await self._handle_ui_request(event)
            return

        if turn is None:
            return

        if event.is_response and event.id == turn.command_id and event.success is False:
            self._fail_turn(PiProcessError(event.error or "pi rejected the prompt"))
            return
        if event.is_response and event.id == turn.command_id and event.disposition == protocol.DISPOSITION_HANDLED:
            # An extension consumed the prompt: no run, and no settle to wait for.
            self._complete_turn(turn, None)
            return

        if event.type == protocol.EV_MESSAGE_UPDATE:
            done = protocol.completed_text(event)
            if done is not None:
                turn.text_parts.append(done)
            return

        if event.type in (
            protocol.EV_TOOL_EXECUTION_START,
            protocol.EV_TOOL_EXECUTION_END,
        ):
            name = protocol.tool_name(event)
            if name and event.type == protocol.EV_TOOL_EXECUTION_START:
                turn.tool_calls.append(name)
            return

        if event.type == protocol.EV_AGENT_END:
            # pi auto-retries transient failures, emitting an agent_end with
            # willRetry=true per attempt; the final one (willRetry falsy) is
            # the run's answer — unless the runtime goes on by itself, which
            # only agent_settled rules out.
            if not event.raw.get("willRetry"):
                turn.last_agent_end = event
            return

        if event.type == protocol.EV_AGENT_SETTLED:
            if turn.last_agent_end is None:
                # Settled with no run behind it: not an answer, and not one to
                # pass off as an empty reply.
                self._fail_turn(PiProcessError("pi settled without ending a run"))
                return
            self._complete_turn(turn, turn.last_agent_end)

    def _complete_turn(self, turn: _Turn, event: PiEvent | None) -> None:
        """End ``turn`` with what its last run ended on; None = no run ended
        (an extension consumed the prompt), which is an empty answer."""
        if event is None:
            if not turn.future.done():
                turn.future.set_result(PiResult(
                    text="".join(turn.text_parts).strip(), tool_calls=turn.tool_calls, unread=self._take_unread(turn),
                ))
            return
        # The answer is what the model said after its last call; what it said
        # before one went out as progress.
        text = "".join(turn.text_parts).strip()
        if not text and not turn.answered_before:
            text = _final_text_from_agent_end(event)
        # An LLM/infra failure (e.g. provider unreachable) yields empty content
        # with stopReason=error. Surface it as an error instead of masquerading
        # as an empty answer, so it is logged distinctly and not silently treated
        # like "no results".
        if not text:
            error = _error_from_agent_end(event, abort_requested=turn.abort_requested)
            if error:
                self._fail_turn(PiProcessError(f"pi LLM error: {error}"))
                return
        if not text and turn.progress:
            # Silence after the last call, with remarks before it: the last
            # remark stands as the answer rather than nothing — a model that
            # said "Done, the comment is posted" and then called nothing more
            # has answered.
            text = turn.progress[-1]
        stop_reason = _stop_reason_from_agent_end(event, abort_requested=turn.abort_requested)
        result = PiResult(
            text=text,
            tool_calls=turn.tool_calls,
            stop_reason=stop_reason,
            model=_model_from_agent_end(event),
            truncated=stop_reason == STOP_LENGTH,
            usage=_usage_from_agent_end(event),
            unread=self._take_unread(turn),
        )
        if not turn.future.done():
            turn.future.set_result(result)

    def _take_unread(self, turn: _Turn) -> tuple[str, ...]:
        """The messages put to the turn that the run ended without reading,
        taken out of pi's queue too — left there, the next prompt would carry
        them, after its own text."""
        unread = tuple(turn.steers)
        turn.steers.clear()
        if unread:
            send = asyncio.ensure_future(self._transport.send(protocol.encode_clear_queue(command_id=protocol.new_command_id())))
            self._sends.add(send)
            send.add_done_callback(self._sent)
        return unread

    def _sent(self, send: "asyncio.Task[None]") -> None:
        self._sends.discard(send)
        if not send.cancelled() and send.exception() is not None:
            logger.warning("pi did not take a command sent as the turn ended: %s", send.exception())

    async def _handle_ui_request(self, event: PiEvent) -> None:
        """Answer a pi ``extension_ui_request``.

        Interactive methods (select/confirm/input/editor) expect a reply;
        fire-and-forget ones (notify, setStatus, setWidget, setTitle, ...) are
        ignored. With a ``UiBridge`` wired, an interactive request is surfaced to
        a human and their answer is sent back (the turn timeout pauses meanwhile);
        without one, the auto-reject backstop replies — allow only an allowlisted
        target — so a locked-down agent can't deadlock on approval.
        """
        request_id = event.id
        if request_id is None:
            return
        method = event.raw.get("method")
        if method not in _INTERACTIVE_UI_METHODS:
            return
        if self._ui_bridge is not None and self._session_id:
            reply = await self._bridge_ui_request(request_id, str(method), event)
        else:
            reply = self._auto_reject_reply(request_id, event)
        try:
            await self._transport.send(reply)
        except Exception as exc:
            logger.debug("failed to answer extension_ui_request: %s", exc)

    async def _bridge_ui_request(self, request_id: str, method: str, event: PiEvent) -> str:
        """Route an interactive request to the human via the bridge, accounting
        for the wait so the turn timeout excludes it. Always resolves."""
        assert self._ui_bridge is not None
        req = UiRequest(
            request_id=request_id,
            method=method,
            title=str(event.raw.get("title") or ""),
            message=str(event.raw.get("message") or ""),
            options=tuple(str(o) for o in (event.raw.get("options") or [])),
            placeholder=str(event.raw.get("placeholder") or ""),
        )
        async with self.pause_clock():
            try:
                outcome = await self._ui_bridge.request(self._session_id, req)
            except Exception as exc:
                logger.exception("ui bridge failed (%s); defaulting to a declined response", exc)
                outcome = UiOutcome(cancelled=True)
        if outcome.cancelled:
            return protocol.encode_extension_ui_response(request_id, cancelled=True)
        return protocol.encode_extension_ui_response(
            request_id, value=outcome.value, confirmed=outcome.confirmed
        )

    def _auto_reject_reply(self, request_id: str, event: PiEvent) -> str:
        """Backstop with no human bridge: allow only an allowlisted target, deny
        the rest, so a locked-down agent can't hang on approval that never comes."""
        target = protocol.tool_name(event) or _ui_target(event)
        allow = target in self._allowed_ui_tools
        return protocol.encode_extension_ui_response(
            request_id, value="Allow" if allow else "Block", confirmed=allow
        )

    def _translate(self, event: PiEvent) -> AgentEvent:
        """Tool activity crosses the port in its neutral shape; everything else
        is handed over as the driver received it.

        Duration is measured here, between the two lines, because the wire
        carries no timing. An end without a start (a build that sends no call
        id, or a start that arrived before this turn) reports zero rather than
        guessing.
        """
        if event.type not in (
            protocol.EV_TOOL_EXECUTION_START,
            protocol.EV_TOOL_EXECUTION_END,
        ):
            return event
        turn = self._turn
        name = protocol.tool_name(event) or ""
        # Older builds send no id; pairing by name is right for them, since
        # they run tools one at a time.
        call_id = protocol.tool_call_id(event) or name
        now = asyncio.get_running_loop().time()
        if event.type == protocol.EV_TOOL_EXECUTION_START:
            if turn is not None:
                turn.tool_started[call_id] = now
            return ToolStarted(call_id=call_id, tool=name, args=protocol.tool_args(event))
        began = turn.tool_started.pop(call_id, None) if turn is not None else None
        return ToolFinished(
            call_id=call_id,
            tool=name,
            is_error=protocol.tool_is_error(event),
            duration_s=0.0 if began is None else now - began,
        )

    async def _notify(self, event: AgentEvent) -> None:
        # The turn's own listener first; the session-wide one is an observer
        # for whoever built the session and only answers when no turn asked.
        turn = self._turn
        callback = turn.on_event if turn is not None and turn.on_event else self._on_event
        if callback is None:
            return
        try:
            result = callback(event)
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            logger.exception("on_event callback failed")


def _tokens_of_message(message: object) -> int:
    """What one of the model's messages cost in tokens, as pi reports it on
    the message (``usage.totalTokens``); 0 for anything else."""
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return 0
    usage = message.get("usage")
    return _int_or_zero(usage.get("totalTokens")) if isinstance(usage, dict) else 0


def _assistant_messages(event: PiEvent) -> list[dict]:
    messages = event.raw.get("messages")
    if not isinstance(messages, list):
        return []
    return [m for m in messages if isinstance(m, dict) and m.get("role") == "assistant"]


def _usage_of_message(message: dict) -> TokenUsage | None:
    """What one of the model's messages cost, as pi puts ``usage`` on it; None
    when the message carries none."""
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    raw_cost = usage.get("cost")
    cost = raw_cost if isinstance(raw_cost, dict) else {}
    return TokenUsage(
        input=_int_or_zero(usage.get("input")), output=_int_or_zero(usage.get("output")),
        cache_read=_int_or_zero(usage.get("cacheRead")), cache_write=_int_or_zero(usage.get("cacheWrite")),
        total=_int_or_zero(usage.get("totalTokens")), cost_usd=_number_or_zero(cost.get("total")),
    )


def _usage_from_agent_end(event: PiEvent) -> TokenUsage | None:
    """What the run's answers cost, summed — pi puts ``usage`` on each
    assistant message; None when no message carried one."""
    total: TokenUsage | None = None
    for message in _assistant_messages(event):
        one = _usage_of_message(message)
        if one is None:
            continue
        total = one if total is None else total + one
    return total


def _model_of_message(message: dict) -> str:
    provider, model = message.get("provider"), message.get("model")
    return unproxied_ref(f"{provider}/{model}") if isinstance(provider, str) and isinstance(model, str) and provider and model else ""


def _model_call_ended(turn: _Turn, message: object) -> ModelCallEnded | None:
    """One answer of the model, as pi's ``turn_end`` carries it: the event
    for the flow, None for a ``turn_end`` that is not the model's."""
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    now = asyncio.get_running_loop().time()
    began = turn.answer_started
    turn.answer_started = None
    stop = message.get("stopReason")
    answered = ModelCallEnded(
        index=turn.answers, model=_model_of_message(message), usage=_usage_of_message(message),
        stop_reason=stop if isinstance(stop, str) else "", duration_s=0.0 if began is None else now - began,
    )
    turn.answers += 1
    return answered


def _number_or_zero(value: object) -> float:
    """A JSON number as a float; anything else — missing, null, a string — is 0."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _int_or_zero(value: object) -> int:
    return int(_number_or_zero(value))


def _model_from_agent_end(event: PiEvent) -> str:
    """provider/model of the run's last answer, "" when it names none."""
    answers = _assistant_messages(event)
    return _model_of_message(answers[-1]) if answers else ""


def _final_text_from_agent_end(event: PiEvent) -> str:
    """Best-effort extraction of assistant text from an agent_end payload.

    Content blocks include thinking/tool blocks — take only ``type=="text"``
    (a bare string content is legacy shorthand for one text block).
    """
    parts: list[str] = []
    for message in _assistant_messages(event):
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ):
                    parts.append(block["text"])
    return "".join(parts).strip()


# How the runtime reports a turn it was told to abort. 0.80 said
# `stopReason: aborted`; since 0.82 the final message says `error` with this
# text instead, and a cancel must not read as a provider failure.
_ABORTED_ERROR_WORDS = ("aborted",)


def _was_aborted(message: dict[str, object], *, requested: bool) -> bool:
    if message.get("stopReason") == "aborted":
        return True
    if not requested or message.get("stopReason") != "error":
        return False
    text = str(message.get("errorMessage") or "").lower()
    return any(word in text for word in _ABORTED_ERROR_WORDS)


def _error_from_agent_end(event: PiEvent, *, abort_requested: bool = False) -> str | None:
    """Return an LLM/infra error message from an agent_end payload, if any.
    An abort the engine asked for is not one, however the runtime words it."""
    messages = event.raw.get("messages")
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("stopReason") == "error" and not _was_aborted(message, requested=abort_requested):
            return message.get("errorMessage") or "unknown error"
    return None


def _stop_reason_from_agent_end(event: PiEvent, *, abort_requested: bool = False) -> str | None:
    reasons = [
        "aborted" if _was_aborted(m, requested=abort_requested) else m.get("stopReason")
        for m in _assistant_messages(event)
        if m.get("stopReason")
    ]
    return reasons[-1] if reasons else None


def _ui_target(event: PiEvent) -> str | None:
    for key in ("toolName", "name", "target", "title"):
        value = event.raw.get(key)
        if isinstance(value, str):
            return value
    return None
