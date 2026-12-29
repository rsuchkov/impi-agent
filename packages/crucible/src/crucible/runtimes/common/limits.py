# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The limits a turn is held to, and the loop that holds it to them.

Four clocks run beside a turn, whichever runtime runs it. The ceiling: a turn
may take so many active seconds in all. The idle watchdog: a process that has
said nothing — no text, no reasoning, no tool activity — for so long while no
tool runs and nobody is waited on has hung, and the turn is stopped as stalled
rather than left to run out the ceiling. The wrap-up: at so many active seconds
the model is told once, by a message read before its next call, to stop calling
tools and say where things stand. The token budget: at so many tokens spent the
model is told once to round off, and a quarter past it the turn is stopped as
over budget.

"Active" excludes the time a person was being waited on — an approver reading a
card, someone answering a question — which the :class:`ActiveClock` keeps. A
driver owns the turn's state and the wire; this module only reads the one and
asks the driver to speak on the other.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from crucible.ports.agent.runtime import BUDGET_NOTE, WRAP_UP_NOTE

# How often the loop re-reads the clocks — also how fast it notices a wait on a
# person starting or ending. Small enough to be responsive, large enough to be cheap.
POLL_INTERVAL = 0.5
# How far past its token budget a turn may go once told to round off: room
# for the answer the note asked for, not for more calls.
BUDGET_STOP_FACTOR = 1.25


@dataclass(frozen=True)
class TurnLimits:
    """What a turn may spend: active seconds in all (``timeout``), seconds of
    silence (``idle_timeout``, 0 = never), active seconds before the wrap-up
    note (``wrap_up_after``, 0 = never), tokens (``tokens_per_turn``, 0 = no
    budget)."""

    timeout: float
    idle_timeout: float = 0.0
    wrap_up_after: float = 0.0
    tokens_per_turn: int = 0


class TurnProgress(Protocol):
    """What the loop reads of a turn in flight — the driver's own record of it."""

    @property
    def tool_running(self) -> bool:
        """A tool call is in flight: silence is the tool's, not a hang."""
        ...

    # The loop's clock reading when the process last said anything for this turn.
    last_event_at: float
    # Tokens the model has spent so far this turn.
    tokens_used: int
    # The wrap-up note went; the driver clears it when a message read mid-turn
    # asks for the note again.
    wrapped_up: bool
    # The budget note went.
    budget_told: bool


class TurnStalled(Exception):
    """The idle watchdog fired. The driver stops the turn and raises its own
    ``AgentStalled``."""


class TurnOverBudget(Exception):
    """The turn spent past its budget and the room to round off. The driver
    stops the turn and raises its own ``AgentOverBudget``."""


class ActiveClock:
    """A turn's active time: the loop's clock minus the time a person was
    being waited on. ``pause`` is reentrant — overlapping waits are counted
    once, for as long as any of them is open — and a wait open when a turn
    begins keeps holding, counted from the turn's start."""

    def __init__(self) -> None:
        # The start of the outermost wait in flight (None when nobody is
        # waiting), how many waits are nested inside it, and the total so far
        # this turn.
        self._started: float | None = None
        self._depth = 0
        self._total = 0.0

    def begin_turn(self) -> None:
        self._total = 0.0
        self._started = asyncio.get_running_loop().time() if self._depth > 0 else None

    @property
    def paused(self) -> bool:
        return self._started is not None

    def active(self, since: float) -> float:
        """Active seconds since ``since`` (a reading of the loop's clock)."""
        return (asyncio.get_running_loop().time() - since) - self._total

    @contextlib.asynccontextmanager
    async def pause(self) -> AsyncGenerator[None]:
        loop = asyncio.get_running_loop()
        if self._depth == 0:
            self._started = loop.time()
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1
            if self._depth == 0 and self._started is not None:
                self._total += loop.time() - self._started
                self._started = None


async def limit_turn[T](
    result: asyncio.Future[T],
    progress: TurnProgress,
    limits: TurnLimits,
    *,
    clock: ActiveClock,
    say: Callable[[str], Awaitable[None]],
) -> T:
    """Await ``result``, holding the turn to ``limits``: raises
    ``asyncio.TimeoutError`` at the ceiling, :class:`TurnStalled` when the idle
    watchdog fires, :class:`TurnOverBudget` a quarter past the token budget,
    and has ``say`` put the wrap-up and budget notes to the turn once each.
    Nothing is checked while the clock is paused; the loop polls so it notices
    a pause starting or ending."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    while True:
        if result.done():
            return result.result()
        if not clock.paused:
            active = clock.active(started)
            if active >= limits.timeout:
                raise asyncio.TimeoutError
            if (
                limits.idle_timeout
                and not progress.tool_running
                and loop.time() - progress.last_event_at >= limits.idle_timeout
            ):
                raise TurnStalled
            if limits.wrap_up_after and not progress.wrapped_up and active >= limits.wrap_up_after:
                progress.wrapped_up = True
                await say(WRAP_UP_NOTE)
            if limits.tokens_per_turn and progress.tokens_used >= limits.tokens_per_turn * BUDGET_STOP_FACTOR:
                raise TurnOverBudget
            if limits.tokens_per_turn and not progress.budget_told and progress.tokens_used >= limits.tokens_per_turn:
                progress.budget_told = True
                await say(BUDGET_NOTE)
        try:
            return await asyncio.wait_for(asyncio.shield(result), timeout=POLL_INTERVAL)
        except asyncio.TimeoutError:
            continue  # re-read the clocks: a pause may have started or ended
