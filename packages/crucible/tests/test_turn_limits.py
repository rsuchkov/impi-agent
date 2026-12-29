# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The limits a turn is held to — the shared loop and the clock it reads
(``runtimes.common.limits``), on a bare future: no runtime behind it."""

import asyncio

import pytest

from crucible.ports.agent.runtime import BUDGET_NOTE, WRAP_UP_NOTE
from crucible.runtimes.common import limits as limits_module
from crucible.runtimes.common.limits import (
    ActiveClock,
    TurnLimits,
    TurnOverBudget,
    TurnStalled,
    limit_turn,
)
from crucible.testing.waiting import wait_until


class Progress:
    """A turn's record as the loop reads it."""

    def __init__(self) -> None:
        self.tool_running = False
        self.last_event_at = asyncio.get_running_loop().time()
        self.tokens_used = 0
        self.wrapped_up = False
        self.budget_told = False


class Said:
    def __init__(self) -> None:
        self.notes: list[str] = []

    async def __call__(self, text: str) -> None:
        self.notes.append(text)


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limits_module, "POLL_INTERVAL", 0.01)


async def _held(limits: TurnLimits, progress: Progress, clock: ActiveClock | None = None, said: Said | None = None):
    loop = asyncio.get_running_loop()
    result: asyncio.Future[str] = loop.create_future()
    task = asyncio.ensure_future(
        limit_turn(result, progress, limits, clock=clock or ActiveClock(), say=said or Said())
    )
    return result, task


async def test_the_result_is_the_futures_once_it_is_done() -> None:
    result, task = await _held(TurnLimits(timeout=5.0), Progress())
    await asyncio.sleep(0.03)
    result.set_result("answer")
    assert await task == "answer"


async def test_a_future_already_done_is_answered_without_a_poll() -> None:
    loop = asyncio.get_running_loop()
    result: asyncio.Future[str] = loop.create_future()
    result.set_result("now")
    assert await limit_turn(result, Progress(), TurnLimits(timeout=0.0), clock=ActiveClock(), say=Said()) == "now"


async def test_the_ceiling_is_active_time() -> None:
    result, task = await _held(TurnLimits(timeout=0.05), Progress())
    with pytest.raises(asyncio.TimeoutError):
        await task
    assert not result.done()  # the loop raises; stopping the turn is the driver's


async def test_time_spent_waiting_on_a_person_does_not_count() -> None:
    clock = ActiveClock()
    result, task = await _held(TurnLimits(timeout=0.08), Progress(), clock)
    async with clock.pause():
        await asyncio.sleep(0.15)  # longer than the ceiling, all of it paused
    assert not task.done()
    result.set_result("late but fine")
    assert await task == "late but fine"


async def test_a_pause_open_when_the_turn_begins_keeps_holding() -> None:
    clock = ActiveClock()
    async with clock.pause():
        clock.begin_turn()
        result, task = await _held(TurnLimits(timeout=0.05), Progress(), clock)
        await asyncio.sleep(0.1)
        assert not task.done()
    result.set_result("ok")
    assert await task == "ok"


async def test_overlapping_pauses_are_counted_once() -> None:
    clock = ActiveClock()
    loop = asyncio.get_running_loop()
    started = loop.time()
    async with clock.pause():
        async with clock.pause():
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.05)
    active = clock.active(started)
    assert active < 0.03  # a tenth of a second waited, counted once and excluded


async def test_a_silent_process_is_stalled_unless_a_tool_is_running() -> None:
    progress = Progress()
    progress.tool_running = True
    result, task = await _held(TurnLimits(timeout=5.0, idle_timeout=0.05), progress)
    await asyncio.sleep(0.12)
    assert not task.done()  # a tool's silence is the tool's
    progress.tool_running = False
    with pytest.raises(TurnStalled):
        await task


async def test_an_event_resets_the_idle_watch() -> None:
    progress = Progress()
    result, task = await _held(TurnLimits(timeout=5.0, idle_timeout=0.08), progress)
    for _ in range(4):
        await asyncio.sleep(0.04)
        progress.last_event_at = asyncio.get_running_loop().time()
    assert not task.done()
    result.set_result("kept talking")
    assert await task == "kept talking"


async def test_no_idle_limit_means_no_stall() -> None:
    result, task = await _held(TurnLimits(timeout=5.0, idle_timeout=0.0), Progress())
    await asyncio.sleep(0.1)
    assert not task.done()
    result.set_result("ok")
    await task


async def test_the_wrap_up_note_goes_once_at_its_time_and_again_when_asked_for() -> None:
    progress, said = Progress(), Said()
    result, task = await _held(TurnLimits(timeout=5.0, wrap_up_after=0.03), progress, said=said)
    await wait_until(lambda: said.notes)
    await asyncio.sleep(0.05)  # a few more readings of the clocks: still once
    assert said.notes == [WRAP_UP_NOTE] and progress.wrapped_up
    progress.wrapped_up = False  # a message read mid-turn asks for the note again
    await wait_until(lambda: len(said.notes) == 2)
    assert said.notes == [WRAP_UP_NOTE, WRAP_UP_NOTE]
    result.set_result("rounded off")
    await task


async def test_the_budget_note_goes_once_and_the_turn_stops_a_quarter_past_the_budget() -> None:
    progress, said = Progress(), Said()
    result, task = await _held(TurnLimits(timeout=5.0, tokens_per_turn=1000), progress, said=said)
    progress.tokens_used = 1000
    await wait_until(lambda: said.notes)
    assert said.notes == [BUDGET_NOTE] and progress.budget_told
    progress.tokens_used = 1200
    await asyncio.sleep(0.05)
    assert said.notes == [BUDGET_NOTE] and not task.done()  # told once; room to round off
    progress.tokens_used = 1250
    with pytest.raises(TurnOverBudget):
        await task


async def test_nothing_is_said_within_the_budget() -> None:
    progress, said = Progress(), Said()
    result, task = await _held(TurnLimits(timeout=5.0, tokens_per_turn=1000), progress, said=said)
    progress.tokens_used = 999
    await asyncio.sleep(0.05)
    result.set_result("ok")
    await task
    assert said.notes == []


async def test_nothing_is_checked_while_the_clock_is_paused() -> None:
    clock, progress, said = ActiveClock(), Progress(), Said()
    progress.tokens_used = 5000
    result, task = await _held(TurnLimits(timeout=5.0, tokens_per_turn=10), progress, clock, said)
    async with clock.pause():
        await asyncio.sleep(0.1)
        assert not task.done() and said.notes == []  # over budget five hundred times, and not told
    with pytest.raises(TurnOverBudget):  # the first check after the pause
        await task
