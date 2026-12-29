# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SessionPool: the live sessions of every agent, bounded, and what happens to
one around a turn.

A session is one conversation's running process, whichever runtime it is. The
pool keeps the ones alive, keyed by the conversation's session id, and owns
everything about them that is not the runtime's protocol: one turn at a time
on a conversation; a bound on how many are alive at once and, optionally, how
many may belong to one agent; a session whose process no longer matches what
its turn asks for — another profile, another working directory — restarted; a
session that failed its turn in a way it cannot recover from dropped; the idle
ones reaped on a timer, or evicted at once when every slot is taken; a turn
interrupted with a grace period before its session is dropped; a message put
to a turn in flight; the clock paused while a person is being waited on; and
the proof each process is issued and the paths it is handed given back when
it closes.

A driver supplies what the pool cannot know: how to start a session
(``start``), what a turn on it is (``turn``), and the fingerprint of what the
process was started with. Memory on disk is the driver's too — the pool only
knows that a dropped session's conversation resumes from it.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from crucible.confinement import ProcessScope
from crucible.ports.agent.confinement import ProcessScopes
from crucible.ports.agent.errors import AgentBusy, AgentError
from crucible.ports.agent.runtime import RuntimeStats, SessionProofs

logger = logging.getLogger(__name__)


class RuntimeSession(Protocol):
    """What the pool asks of a session, whichever runtime is behind it."""

    # The id this process proves itself under to the tool server ("" = none).
    proof_session_id: str
    # The paths the application handed this process (None = unconfined).
    process_scope: ProcessScope | None

    @property
    def busy(self) -> bool:
        """A turn is in flight."""
        ...

    @property
    def usable(self) -> bool:
        """Another turn may run here. False once the process is gone or the
        session poisoned (a turn stopped mid-flight could otherwise answer
        the next one): the pool then drops it and the conversation resumes
        from its memory in a fresh process."""
        ...

    def start(self) -> None:
        """Begin listening to the process. Once, before the first turn."""
        ...

    async def steer(self, text: str) -> bool:
        """Put ``text`` to the turn in flight; False when none is."""
        ...

    async def cancel(self, *, timeout: float) -> bool:
        """Interrupt the turn in flight; True once it has ended, False if the
        runtime did not end it within ``timeout``."""
        ...

    async def close(self) -> None: ...

    def pause_clock(self) -> AbstractAsyncContextManager[None]:
        """Exclude the time inside from the turn's limits: a person is being
        waited on."""
        ...


@dataclass
class ManagedSession[S: RuntimeSession]:
    session: S
    agent: str  # whose per-agent permit this session holds
    created_at: float
    # What its process was started with: a turn that arrives with another
    # restarts the process — as does one that arrives with another working
    # directory (``cwd``).
    fingerprint: str = ""
    cwd: str = ""
    last_used: float = 0.0


class SessionPool[S: RuntimeSession]:
    def __init__(
        self,
        *,
        capacity: int = 4,
        per_agent: int = 0,
        idle_ttl: float = 1800.0,
        acquire_timeout: float = 120.0,
        evict_idle_on_pressure: bool = True,
        cancel_grace: float = 10.0,
        proofs: SessionProofs | None = None,
        scopes: ProcessScopes | None = None,
    ) -> None:
        self._capacity = capacity
        self._waiting = 0  # turns queued for a slot right now, for stats()
        self._semaphore = asyncio.Semaphore(capacity)
        # A second, per-agent bound. The global one stops the machine being
        # swamped; this one stops ONE agent taking every slot and leaving the
        # others queueing behind it — which matters more once an agent's
        # processes are somebody else's resources, not this container's.
        # 0 = no separate bound.
        self._per_agent = per_agent
        self._agent_semaphores: dict[str, asyncio.Semaphore] = {}
        self._idle_ttl = idle_ttl
        # How long a turn may wait for a free slot. A permit is held for as long
        # as its session lives — including while it idles out its TTL — so
        # without a bound a turn can wait forever, and the per-turn timeout
        # never even starts (it applies after the session exists).
        self._acquire_timeout = acquire_timeout
        # When every permit is held, drop the session that has gone unused the
        # longest rather than make the new turn wait for the reaper. A permit is
        # held for a session's whole life, idle included, so without this a few
        # conversations that each said one thing can keep a pool full for the
        # length of the idle TTL while a live one queues. Memory is on disk; the
        # evicted conversation's next turn resumes it.
        self._evict_idle = evict_idle_on_pressure
        # How long cancel() gives the runtime to end the interrupted turn by
        # itself before the session is dropped instead.
        self._cancel_grace = cancel_grace
        # Issues each process a secret for its own session, so a tool call can
        # prove which conversation it belongs to and not merely say so.
        self._proofs = proofs
        # Where the application says each process's paths are.
        self._scopes = scopes
        self._sessions: dict[str, ManagedSession[S]] = {}
        # Lock objects are NEVER removed: a waiter queued on a dropped lock and
        # a newcomer on a fresh one would otherwise run two turns concurrently
        # on the same conversation.
        self._locks: dict[str, asyncio.Lock] = {}
        self._reaper_task: asyncio.Task[None] | None = None

    # -- turns -----------------------------------------------------------------

    async def run[T](
        self,
        agent: str,
        key: str,
        *,
        fingerprint: str,
        cwd: str | None,
        start: Callable[[], Awaitable[S]],
        turn: Callable[[S], Awaitable[T]],
    ) -> T:
        """One turn on the conversation ``key`` of ``agent``: on its live
        session, or on one ``start`` makes — also when the live one was
        started with another ``fingerprint`` or in another ``cwd`` (the
        runtime bakes those in at spawn, so the conversation gets a new
        process; its memory is on disk and the new one resumes it). Turns on
        one conversation are serialised. A session left unusable by its turn
        is dropped, and the turn's failure raised as it is."""
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            managed = self._sessions.get(key)
            if managed is not None and (managed.fingerprint != fingerprint or managed.cwd != (cwd or "")):
                logger.info("session %s: its profile or directory changed; restarting its process", key)
                await self.drop(key)
                managed = None
            if managed is None:
                session = await self._start(agent, start)
                managed = ManagedSession(
                    session=session, agent=agent, created_at=self._now(),
                    fingerprint=fingerprint, cwd=cwd or "",
                )
                self._sessions[key] = managed
            try:
                result = await turn(managed.session)
            except AgentError:
                if not managed.session.usable:
                    await self.drop(key)
                raise
            managed.last_used = self._now()
            return result

    async def run_once[T](
        self, agent: str, *, start: Callable[[], Awaitable[S]], turn: Callable[[S], Awaitable[T]],
    ) -> T:
        """One turn on a session of its own, closed right after: a memoryless run."""
        session = await self._start(agent, start)
        try:
            return await turn(session)
        finally:
            await self._close(session, agent)

    async def _start(self, agent: str, start: Callable[[], Awaitable[S]]) -> S:
        await self._acquire(agent)
        try:
            session = await start()
            session.start()
            return session
        except Exception:
            self._release_permits(agent)
            raise

    # -- control ---------------------------------------------------------------

    def holds(self, key: str) -> bool:
        """A live session for ``key``."""
        return key in self._sessions

    def live(self, key: str) -> S | None:
        """The live session of ``key``, if one is: for a word to it from
        outside its turns, which neither waits for one nor starts one."""
        managed = self._sessions.get(key)
        return managed.session if managed is not None else None

    def lock(self, key: str) -> asyncio.Lock:
        """The conversation's lock, for whoever has to serialise with its turns
        (a reset deleting its memory)."""
        return self._locks.setdefault(key, asyncio.Lock())

    async def join(self, key: str, text: str) -> bool:
        """Put ``text`` to the turn running on ``key``; False when none is."""
        managed = self._sessions.get(key)
        if managed is None or not managed.session.busy:
            return False
        return await managed.session.steer(text)

    async def cancel(self, key: str) -> bool:
        """Interrupt the turn running on ``key``, keeping the session for the
        next one. A runtime that does not end the turn within the grace period
        is dropped instead — memory on disk is untouched, so the next turn
        still resumes the conversation, in a fresh process."""
        managed = self._sessions.get(key)
        if managed is None or not managed.session.busy:
            return False
        if not await managed.session.cancel(timeout=self._cancel_grace):
            logger.warning(
                "session %s did not end its turn within %.0fs of being cancelled; dropping it",
                key, self._cancel_grace,
            )
            await self.drop(key)
        return True

    def human_wait(self, key: str) -> AbstractAsyncContextManager[None]:
        """The pause the tool server takes while its gate waits on a person:
        the live session's own clock pause, or nothing if no such session is
        running (the call then costs the caller nothing either)."""
        managed = self._sessions.get(key)
        if managed is None:
            return contextlib.nullcontext()
        return managed.session.pause_clock()

    def stats(self) -> RuntimeStats:
        return RuntimeStats(
            alive=len(self._sessions),
            busy=sum(1 for m in self._sessions.values() if m.session.busy),
            capacity=self._capacity,
            waiting=self._waiting,
        )

    # -- lifecycle -------------------------------------------------------------

    def start_reaper(self, interval: float = 60.0) -> None:
        if self._reaper_task is None:
            self._reaper_task = asyncio.ensure_future(self._reap_loop(interval))

    async def close(self) -> None:
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            self._reaper_task = None
        for key in list(self._sessions):
            await self.drop(key)

    async def drop(self, key: str) -> None:
        """End the session for ``key``, freeing its slot at once."""
        managed = self._sessions.pop(key, None)
        if managed is not None:
            if self._proofs is not None:
                self._proofs.revoke(key)
            await self._close(managed.session, managed.agent)

    async def drop_live(self, key: str) -> bool:
        """End the live session for ``key``, if there is one — after a turn
        running on it, under the conversation's lock. False when none was."""
        if not self.holds(key):
            return False
        async with self.lock(key):
            held = self.holds(key)
            await self.drop(key)
        return held

    async def drop_idle(self, agent: str) -> int:
        """Drop ``agent``'s idle sessions, so its next turn starts a fresh
        process (what a profile reload needs for what the fingerprint does not
        carry — the files the runtime reads only when it starts). Sessions
        with a turn in flight are left alone; the reaper collects them once
        they idle. Returns how many were dropped."""
        stale = [
            key for key, managed in self._sessions.items()
            if managed.agent == agent and not managed.session.busy
        ]
        for key in stale:
            logger.info("Dropping session %s for reload", key)
            await self.drop(key)
        return len(stale)

    # -- internals -------------------------------------------------------------

    async def _acquire(self, agent: str) -> None:
        """One permit from the agent's own bound, then one from the global one.

        That order, not the other way round: holding a global slot while queueing
        for an agent slot would let a busy agent occupy the whole machine's
        allowance with turns that have not started.
        """
        deadline = self._acquire_timeout
        agent_permit = self._agent_semaphore(agent)
        self._waiting += 1
        took_agent_permit = False
        try:
            if agent_permit is not None:
                if agent_permit.locked():
                    await self._make_room(agent)
                await asyncio.wait_for(agent_permit.acquire(), deadline)
                took_agent_permit = True
            if self._semaphore.locked():
                await self._make_room(None)
            await asyncio.wait_for(self._semaphore.acquire(), deadline)
        except TimeoutError as exc:
            if agent_permit is not None and took_agent_permit:
                # Only release what we actually took: the global wait is the one
                # that timed out here, so the agent permit is ours.
                agent_permit.release()
            # Every slot is taken, most likely by sessions idling out their TTL.
            # Still a timeout to the caller — nothing ran, try later — but its
            # own kind, because "the engine is full" and "the model is
            # unavailable" send a person to look in different places.
            raise AgentBusy(
                f"no runtime slot for {agent} within {deadline:.0f}s "
                f"({len(self._sessions)} session(s) alive)"
            ) from exc
        finally:
            self._waiting -= 1

    async def _make_room(self, agent: str | None) -> None:
        """Every permit is taken: evict the least recently used idle session —
        of ``agent`` when its own bound is the one exhausted, of anyone when the
        global one is. A session is left alone while a turn runs on it, and
        while a turn is about to (its lock is held: the window between taking
        the lock and sending the prompt). Dropping it frees both its permits."""
        if not self._evict_idle:
            return
        idle = [
            (managed.last_used or managed.created_at, key)
            for key, managed in self._sessions.items()
            if (agent is None or managed.agent == agent)
            and not managed.session.busy
            and not ((held := self._locks.get(key)) is not None and held.locked())
        ]
        if not idle:
            return
        _, victim = min(idle)
        logger.info(
            "runtime full: dropping idle session %s to make room (%d alive)",
            victim, len(self._sessions),
        )
        await self.drop(victim)

    def _release_permits(self, agent: str) -> None:
        self._semaphore.release()
        agent_permit = self._agent_semaphore(agent)
        if agent_permit is not None:
            agent_permit.release()

    def _agent_semaphore(self, agent: str) -> asyncio.Semaphore | None:
        if self._per_agent <= 0:
            return None
        existing = self._agent_semaphores.get(agent)
        if existing is None:
            existing = asyncio.Semaphore(self._per_agent)
            self._agent_semaphores[agent] = existing
        return existing

    async def _close(self, session: S, agent: str) -> None:
        try:
            await session.close()
        finally:
            try:
                # A proof dies with its process — a memoryless run's included,
                # which no session key names — and its paths go back to the
                # application.
                if self._proofs is not None and session.proof_session_id:
                    self._proofs.revoke(session.proof_session_id)
                if self._scopes is not None and session.process_scope is not None:
                    self._scopes.release(agent, session.process_scope)
            finally:
                self._release_permits(agent)

    async def _reap_loop(self, interval: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                await self._reap_once()
        except asyncio.CancelledError:
            raise

    async def _reap_once(self) -> None:
        cutoff = self._now() - self._idle_ttl
        stale = [
            key
            for key, managed in self._sessions.items()
            # Never-used sessions age by created_at (last_used == 0 must not
            # mean immortal); busy sessions are skipped mid-turn.
            if not managed.session.busy
            and (managed.last_used or managed.created_at) < cutoff
        ]
        for key in stale:
            logger.info("Reaping idle session %s", key)
            await self.drop(key)

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()
