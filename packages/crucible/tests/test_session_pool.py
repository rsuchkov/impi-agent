# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The shared session pool (``runtimes.common.pool``) over a bare fake session:
what it does to a session around a turn, whichever runtime is behind it."""

import asyncio
import contextlib
from dataclasses import dataclass, field

import pytest

from crucible.confinement import ProcessScope
from crucible.ports.agent.errors import AgentBusy, AgentError, AgentTimeout
from crucible.runtimes.common.pool import ManagedSession, SessionPool
from crucible.testing.waiting import wait_until


class FakeSession:
    def __init__(self, *, error: Exception | None = None, usable_after_error: bool = False) -> None:
        self.proof_session_id = ""
        self.process_scope: ProcessScope | None = None
        self.busy = False
        self.usable = True
        self.started = False
        self.closed = False
        self.steered: list[str] = []
        self.cancelled = False
        self.cancel_result = True
        self.paused = 0
        self.turns: list[str] = []
        self._error = error
        self._usable_after_error = usable_after_error

    def start(self) -> None:
        self.started = True

    async def run(self, message: str) -> str:
        self.turns.append(message)
        if self._error is not None:
            self.usable = self._usable_after_error
            raise self._error
        return f"answer:{message}"

    async def steer(self, text: str) -> bool:
        self.steered.append(text)
        return True

    async def cancel(self, *, timeout: float) -> bool:
        self.cancelled = True
        return self.cancel_result

    async def close(self) -> None:
        self.closed = True

    def pause_clock(self):
        self.paused += 1
        return contextlib.nullcontext()


@dataclass
class Proofs:
    issued: list[str] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)

    def issue(self, session_id: str) -> str:
        self.issued.append(session_id)
        return f"proof-{session_id}"

    def revoke(self, session_id: str) -> None:
        self.revoked.append(session_id)


@dataclass
class Scopes:
    released: list[tuple[str, ProcessScope]] = field(default_factory=list)

    async def scope_for(self, agent: str, session_id: str | None, *, cwd: str | None = None) -> ProcessScope:
        return ProcessScope()

    def release(self, agent: str, scope: ProcessScope) -> None:
        self.released.append((agent, scope))


def _starter(session: FakeSession):
    async def start() -> FakeSession:
        return session
    return start


async def _turn(session: FakeSession, message: str = "hi") -> str:
    return await session.run(message)


async def _run(pool: SessionPool[FakeSession], session: FakeSession, key: str = "assistant--T1", *,
               agent: str = "assistant", fingerprint: str = "fp", cwd: str | None = None, message: str = "hi") -> str:
    return await pool.run(agent, key, fingerprint=fingerprint, cwd=cwd, start=_starter(session),
                          turn=lambda s: _turn(s, message))


async def test_a_conversation_keeps_its_session_across_turns() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    first, second = FakeSession(), FakeSession()
    assert await _run(pool, first, message="one") == "answer:one"
    assert await _run(pool, second, message="two") == "answer:two"
    assert first.turns == ["one", "two"] and first.started and not second.started
    assert pool.holds("assistant--T1") and not pool.holds("assistant--T2")


async def test_turns_on_one_conversation_are_serialised() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    order: list[str] = []

    class Slow(FakeSession):
        async def run(self, message: str) -> str:
            order.append(f"start:{message}")
            await asyncio.sleep(0.02)
            order.append(f"end:{message}")
            return message

    session = Slow()
    await asyncio.gather(_run(pool, session, message="a"), _run(pool, session, message="b"))
    assert order == ["start:a", "end:a", "start:b", "end:b"]


async def test_another_fingerprint_or_directory_restarts_the_process() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    first, second, third = FakeSession(), FakeSession(), FakeSession()
    await _run(pool, first, fingerprint="fp1")
    await _run(pool, second, fingerprint="fp2")
    assert first.closed and second.turns == ["hi"]
    await _run(pool, third, fingerprint="fp2", cwd="/elsewhere")
    assert second.closed and third.turns == ["hi"]


async def test_a_turn_that_leaves_the_session_unusable_drops_it_and_keeps_the_lock() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    broken, fresh = FakeSession(error=AgentTimeout("slow")), FakeSession()
    with pytest.raises(AgentTimeout):
        await _run(pool, broken)
    assert broken.closed and not pool.holds("assistant--T1")
    lock = pool.lock("assistant--T1")
    await _run(pool, fresh)
    assert fresh.turns == ["hi"] and pool.lock("assistant--T1") is lock


async def test_a_turn_that_fails_but_leaves_the_session_usable_keeps_it() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    session = FakeSession(error=AgentError("the model refused"), usable_after_error=True)
    with pytest.raises(AgentError):
        await _run(pool, session)
    assert not session.closed and pool.holds("assistant--T1")


async def test_a_failure_that_is_not_the_agents_passes_through_untouched() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    session = FakeSession(error=RuntimeError("a bug"))
    with pytest.raises(RuntimeError):
        await _run(pool, session)
    assert not session.closed and pool.holds("assistant--T1")


async def test_a_memoryless_run_closes_its_session_and_frees_its_slot_even_on_failure() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=1, acquire_timeout=0.05)
    once, failing, after = FakeSession(), FakeSession(error=AgentError("x")), FakeSession()
    assert await pool.run_once("assistant", start=_starter(once), turn=_turn) == "answer:hi"
    assert once.closed and once.started
    with pytest.raises(AgentError):
        await pool.run_once("assistant", start=_starter(failing), turn=_turn)
    assert failing.closed
    await _run(pool, after)  # the slot came back both times


async def test_a_session_that_fails_to_start_gives_its_permit_back() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=1, acquire_timeout=0.05)

    async def start() -> FakeSession:
        raise OSError("no such program")

    with pytest.raises(OSError):
        await pool.run("assistant", "assistant--T1", fingerprint="fp", cwd=None, start=start, turn=_turn)
    await _run(pool, FakeSession())
    assert pool.stats().alive == 1


async def test_a_full_pool_is_busy_after_the_acquire_timeout() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=1, acquire_timeout=0.05, evict_idle_on_pressure=False)
    await _run(pool, FakeSession(), "assistant--T1")
    with pytest.raises(AgentBusy, match="no runtime slot for assistant"):
        await _run(pool, FakeSession(), "assistant--T2")
    assert pool.stats().waiting == 0


async def test_a_waiting_turn_takes_the_slot_a_dropped_session_frees() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=1, acquire_timeout=5.0, evict_idle_on_pressure=False)
    await _run(pool, FakeSession(), "assistant--T1")
    waiting = asyncio.ensure_future(_run(pool, FakeSession(), "assistant--T2"))
    await wait_until(lambda: pool.stats().waiting == 1)
    await pool.drop("assistant--T1")
    assert await waiting == "answer:hi"


async def test_a_full_pool_evicts_the_longest_unused_idle_session() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=2, acquire_timeout=0.05)
    a, b, c = FakeSession(), FakeSession(), FakeSession()
    await _run(pool, a, "assistant--A")
    await _run(pool, b, "assistant--B")
    await _run(pool, c, "assistant--C")
    assert a.closed and set(pool._sessions) == {"assistant--B", "assistant--C"}


async def test_a_busy_session_and_one_about_to_start_are_never_evicted() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=1, acquire_timeout=0.05)
    held = FakeSession()
    await _run(pool, held, "assistant--A")
    held.busy = True
    with pytest.raises(AgentBusy):
        await _run(pool, FakeSession(), "assistant--B")
    held.busy = False
    async with pool.lock("assistant--A"):  # a turn is about to be sent
        with pytest.raises(AgentBusy):
            await _run(pool, FakeSession(), "assistant--C")
    assert not held.closed


async def test_an_agents_own_bound_evicts_only_that_agents_sessions() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=4, per_agent=1, acquire_timeout=0.05)
    mine, theirs, next_mine = FakeSession(), FakeSession(), FakeSession()
    await _run(pool, mine, "assistant--A")
    await _run(pool, theirs, "developer--A", agent="developer")
    await _run(pool, next_mine, "assistant--B")
    assert mine.closed and not theirs.closed


async def test_a_timed_out_wait_for_the_agents_own_slot_takes_nothing() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=4, per_agent=1, acquire_timeout=0.05, evict_idle_on_pressure=False)
    held = FakeSession()
    await _run(pool, held, "assistant--A")
    held.busy = True
    with pytest.raises(AgentBusy):
        await _run(pool, FakeSession(), "assistant--B")
    with pytest.raises(AgentBusy):  # still full: nothing leaked back in
        await _run(pool, FakeSession(), "assistant--C")
    assert pool.stats() .capacity == 4 and pool.stats().alive == 1


async def test_the_reaper_drops_idle_and_never_used_sessions_but_not_busy_ones() -> None:
    pool: SessionPool[FakeSession] = SessionPool(idle_ttl=10.0)
    used, never, busy = FakeSession(), FakeSession(), FakeSession()
    await _run(pool, used, "assistant--used")
    old = pool._now() - 100.0
    pool._sessions["assistant--used"].last_used = old
    pool._sessions["assistant--never"] = ManagedSession(session=never, agent="assistant", created_at=old)
    busy.busy = True
    pool._sessions["assistant--busy"] = ManagedSession(session=busy, agent="assistant", created_at=old, last_used=old)
    await pool._semaphore.acquire()
    await pool._semaphore.acquire()
    await pool._reap_once()
    assert used.closed and never.closed and not busy.closed
    assert set(pool._sessions) == {"assistant--busy"}


async def test_cancel_interrupts_a_live_turn_and_drops_a_session_that_would_not_stop() -> None:
    pool: SessionPool[FakeSession] = SessionPool(cancel_grace=0.01)
    polite, stubborn = FakeSession(), FakeSession()
    await _run(pool, polite, "assistant--a")
    await _run(pool, stubborn, "assistant--b")
    assert await pool.cancel("assistant--a") is False  # idle: nothing to interrupt
    polite.busy = stubborn.busy = True
    stubborn.cancel_result = False
    assert await pool.cancel("assistant--a") is True and polite.cancelled and not polite.closed
    assert await pool.cancel("assistant--b") is True and stubborn.closed and not pool.holds("assistant--b")
    assert await pool.cancel("assistant--nobody") is False


async def test_join_reaches_the_busy_session_and_nobody_else() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    session = FakeSession()
    await _run(pool, session)
    assert await pool.join("assistant--T1", "psst") is False
    session.busy = True
    assert await pool.join("assistant--T1", "psst") is True and session.steered == ["psst"]
    assert await pool.join("assistant--T2", "psst") is False


async def test_human_wait_pauses_the_live_session_and_costs_nothing_otherwise() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    session = FakeSession()
    await _run(pool, session)
    async with pool.human_wait("assistant--T1"):
        pass
    async with pool.human_wait("assistant--nobody"):
        pass
    assert session.paused == 1


async def test_stats_count_what_is_alive_busy_and_waiting() -> None:
    pool: SessionPool[FakeSession] = SessionPool(capacity=3)
    a, b = FakeSession(), FakeSession()
    await _run(pool, a, "assistant--a")
    await _run(pool, b, "assistant--b")
    b.busy = True
    stats = pool.stats()
    assert (stats.alive, stats.busy, stats.capacity, stats.waiting) == (2, 1, 3, 0)


async def test_drop_idle_drops_the_agents_idle_sessions_alone() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    a1, a2, other = FakeSession(), FakeSession(), FakeSession()
    await _run(pool, a1, "assistant--T1")
    await _run(pool, a2, "assistant--T2")
    await _run(pool, other, "assistant-two--T1", agent="assistant-two")
    a2.busy = True
    assert await pool.drop_idle("assistant") == 1
    assert a1.closed and not a2.closed and not other.closed
    assert await pool.drop_idle("nobody") == 0


async def test_a_dropped_sessions_proof_is_revoked_and_its_paths_handed_back() -> None:
    proofs, scopes = Proofs(), Scopes()
    pool: SessionPool[FakeSession] = SessionPool(proofs=proofs, scopes=scopes)
    session = FakeSession()
    session.proof_session_id = "assistant--T1"
    session.process_scope = ProcessScope()
    await _run(pool, session)
    await pool.drop("assistant--T1")
    assert proofs.revoked == ["assistant--T1", "assistant--T1"]  # by key, and the process's own
    assert scopes.released == [("assistant", session.process_scope)]


async def test_close_drops_every_session_and_stops_the_reaper() -> None:
    pool: SessionPool[FakeSession] = SessionPool()
    a, b = FakeSession(), FakeSession()
    await _run(pool, a, "assistant--a")
    await _run(pool, b, "assistant--b")
    pool.start_reaper(60.0)
    await pool.close()
    assert a.closed and b.closed and pool.stats().alive == 0 and pool._reaper_task is None
