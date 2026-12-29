# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The loop that fires due tasks, and the accounting that says what happened.

Shape of a tick: read what is due, decide one of four things for each task
(overlap / too soon after a restart / missed / run), and write a heartbeat. Every
decision leaves a row behind, so "why didn't it run" always has an answer.

Three properties this file exists to hold:

- **Nothing fires twice.** The store's claim advances the schedule in the same
  transaction as the lease, so an occurrence is spoken for before any work
  starts and a crash cannot bring it back.
- **The loop cannot die quietly.** A tick that raises is logged, recorded in the
  heartbeat and followed by another tick; only cancellation ends the loop. The
  engine supervises it beside the gateways.
- **A failure always reaches a human.** Every terminal run is written with
  ``notified = 0`` and delivered later, so the notice survives the restart that
  caused the failure.
"""

import asyncio
import logging
import os
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.chat.types import EventReport
from crucible.ports.engine_turn import (
    ConversationBusy,
    DispatchError,
    TurnDispatcher,
    TurnRequest,
)
from crucible.ports.replica import Replica, Replicas
from crucible.ports.telemetry import TaskRan, Telemetry
from crucible.scheduler.ports import (
    Notifier,
    PromptRunner,
    TurnHook,
    TurnRefused,
    WatchDone,
    Watched,
    WatchGone,
    WatchHook,
    WatchPending,
)
from crucible.scheduler.triggers import (
    Trigger,
    advance_past,
    from_iso,
    grace_window,
    to_iso,
    utc_now,
)
from crucible.store.base import (
    MODE_PROMPT,
    MODE_WATCH,
    NOTIFY_ALWAYS,
    NOTIFY_NEVER,
    ON_MISSED_SKIP,
    RUN_BUSY,
    RUN_CANCELLED,
    RUN_DEADLINE,
    RUN_EMPTY,
    RUN_ERROR,
    RUN_GONE,
    RUN_INTERRUPTED,
    RUN_MISSED,
    RUN_NO_AGENT,
    RUN_NOT_ADMITTED,
    RUN_OK,
    RUN_OVERLAP,
    RUN_REFUSED,
    RUN_RUNNING,
    RUN_STOPPED,
    RUN_TIMEOUT,
    STATE_DONE,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_RUNNING,
    TRIGGERED_CATCHUP,
    TRIGGERED_RETRY,
    TRIGGERED_SCHEDULE,
    SchedulerHeartbeat,
    TaskRecord,
    TaskRunRecord,
    TaskStore,
)

logger = logging.getLogger(__name__)

# The shortest the loop will wait. Only reached when work is already overdue —
# a backlog the concurrency cap held back, or a run outlasting its own period —
# where the honest answer to "when is the next occurrence" is "now" and sleeping
# on it would be a busy loop against the store.
_MIN_SLEEP_S = 0.5

# TurnOutcome -> what the run is recorded as. The three the flow already told the
# user about keep their own statuses so the notifier can stay quiet about them.
_STATUS_BY_OUTCOME = {
    TurnOutcome.REPLIED: RUN_OK,
    TurnOutcome.ACTED: RUN_OK,
    # The answer was posted, cut by the model's length limit and said so; the
    # run did its job.
    TurnOutcome.TRUNCATED: RUN_OK,
    # A task asks for no shape; an answer that missed one was posted all the
    # same, and the run did its job.
    TurnOutcome.OFF_SCHEMA: RUN_OK,
    TurnOutcome.EMPTY: RUN_EMPTY,
    TurnOutcome.TIMEOUT: RUN_TIMEOUT,
    TurnOutcome.ERROR: RUN_ERROR,
    TurnOutcome.DUPLICATE: RUN_ERROR,
    # A person stopped the run's turn: its own status, so it is neither the
    # engine's failure nor a shutdown's "cancelled".
    TurnOutcome.STOPPED: RUN_STOPPED,
    # The application did not admit the run's turn (a run acts as nobody, and
    # a rule may want a person): its own status, not the engine's failure.
    TurnOutcome.NOT_ADMITTED: RUN_NOT_ADMITTED,
}
# In turn mode the flow posts its own message for these, so a notice would be a
# second one about the same thing.
_FLOW_REPORTED = frozenset({RUN_TIMEOUT, RUN_ERROR, RUN_EMPTY, RUN_STOPPED, RUN_NOT_ADMITTED})
_SUCCEEDED = frozenset({RUN_OK})
# Not a success, not a failure: a watch that ended because there was nothing
# left to wait for, or a turn a person stopped, does not count towards pausing
# anything.
_ENDED = frozenset({RUN_GONE, RUN_STOPPED, RUN_NOT_ADMITTED, RUN_BUSY, RUN_REFUSED})
# How often a running scheduler forgets finished tasks and old runs.
PRUNE_EVERY_S = 3600
# The report a watch's turn carries when the watch gave up: the scheduler's
# own words, since the application was never able to say what happened.
SCHEDULER_SOURCE = "scheduler"  # the source of the events the scheduler itself reports: a task's text, a watch given up
# How long one check of a watch may take. The ticker asks its due tasks one
# after another, so a hook that never answers would stop every task on the
# engine; one that is slow is asked again next period instead.
WATCH_CHECK_TIMEOUT_S = 10.0


class Scheduler:
    """One ticker over the task store. Started by the composition root and
    awaited beside the gateways, so a crash restarts it instead of ending it."""

    def __init__(
        self,
        store: TaskStore,
        *,
        dispatcher: TurnDispatcher,
        prompts: PromptRunner,
        notifier: Notifier,
        watches: WatchHook | None = None,
        turn_hook: TurnHook | None = None,
        owns: Callable[[TaskRecord], Awaitable[bool]] | None = None,
        owns_grace_s: float | None = None,
        replica: Replica | None = None,
        replicas: Replicas | None = None,
        busy_retry_s: float | None = None,
        tick_s: float = 20.0,
        startup_grace_s: float = 60.0,
        lease_s: float = 3600.0,
        run_deadline_s: float = 900.0,
        max_concurrent: int = 2,
        max_failures: int = 5,
        keep_runs: int = 50,
        retention_days: int = 30,
        version: str = "",
        clock: Callable[[], datetime] = utc_now,
        telemetry: Telemetry | None = None,
    ) -> None:
        self._store = store
        self._telemetry = telemetry
        self._dispatcher = dispatcher
        self._prompts = prompts
        self._notifier = notifier
        # Who answers a watch task's "has it happened yet?". None = no
        # application wired one: a watch ends at its first check, with a row
        # saying so, rather than asking forever.
        self._watches = watches
        # The application's word before a scheduled turn: the person proven
        # again and the scope the turn runs under, or a refusal. None = the
        # turn runs under the dispatcher's scope, as nobody's.
        self._turn_hook = turn_hook
        # Whether a due task is this replica's to run — the application's
        # answer (where the conversation lives, who holds the gateway); None
        # = every due task is. A task nobody owned for ``owns_grace_s`` (three
        # ticks) runs wherever it is seen, so a rule that always says no
        # cannot starve a task.
        self._owns = owns
        self._owns_grace_s = owns_grace_s if owns_grace_s is not None else 3 * tick_s
        # This process among the replicas sharing the store, when it is one of
        # several: a run names it, and is lost with its lease — not with the
        # restart of another replica.
        self._replica = replica.id if replica is not None else ""
        self._replicas = replicas
        # A run into a conversation with a turn going is not a failure: the
        # task is tried again this much later, inside its own window.
        self._busy_retry_s = busy_retry_s if busy_retry_s is not None else tick_s
        self._stopping = False
        self._tick_s = tick_s
        self._startup_grace_s = startup_grace_s
        self._lease_s = lease_s
        self._run_deadline_s = run_deadline_s
        self._max_concurrent = max_concurrent
        self._max_failures = max_failures
        self._keep_runs = keep_runs
        self._retention_days = retention_days
        self._pruned_at: datetime | None = None
        self._version = version
        self._now = clock
        # New on every process start: that is what makes a run left behind by a
        # previous engine recognizably not ours.
        self._id = uuid.uuid4().hex[:12]
        self._started_at = self._now()
        self._inflight: dict[str, asyncio.Task[None]] = {}
        self._tick_seq = 0
        self._last_error = ""
        self._last_error_at = ""

    # -- the loop ------------------------------------------------------------

    async def run(self) -> None:
        """Tick until cancelled. Never exits on its own: a failing tick is
        recorded and followed by the next one, because a scheduler that dies
        quietly is indistinguishable from one with nothing to do."""
        await self.recover()
        logger.info(
            "scheduler %s up: tick %.0fs, deadline %.0fs, %d concurrent",
            self._id, self._tick_s, self._run_deadline_s, self._max_concurrent,
        )
        while True:
            upcoming: datetime | None = None
            try:
                upcoming = await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._note_error(exc)
                logger.exception("scheduler tick failed")
                await self._write_heartbeat()
            await asyncio.sleep(self._sleep_for(upcoming))

    async def stop(self, *, drain_s: float = 0.0) -> None:
        """Stop taking work; let what is in flight finish for ``drain_s``, then
        cancel the rest. Best-effort ``cancelled`` rows; the guaranteed verdict
        is another scheduler finding the run lost with this replica's lease."""
        self._stopping = True
        pending = list(self._inflight.values())
        if pending and drain_s > 0:
            await asyncio.wait(pending, timeout=drain_s)
        for task in list(self._inflight.values()):
            task.cancel()
        if self._inflight:
            await asyncio.gather(*self._inflight.values(), return_exceptions=True)

    async def recover(self) -> None:
        """What a previous engine left mid-run. Deliberately does NOT sweep for
        catch-up: the ordinary tick decides run-vs-miss, and one code path making
        that call is worth more than a faster first reaction."""
        await self._recover_lost(at_start=True)
        await self._prune()

    async def _prune(self) -> None:
        """Forget finished tasks and old runs past the retention. At start and
        then hourly on the tick: a process that runs for weeks would otherwise
        keep a month of finished one-offs for every day it is up."""
        before = self._iso(self._now() - timedelta(days=self._retention_days))
        await self._store.prune_tasks(done_before=before)
        await self._store.prune_runs(keep_per_task=self._keep_runs, before=before)
        self._pruned_at = self._now()

    async def tick(self) -> datetime | None:
        """Fire what is due; answer when the soonest occurrence falls after that.

        The read reaches one tick INTO THE FUTURE, but only what is due right now
        is dispatched. The rest is not remembered — it is read again at its own
        moment, with a fresh ``now``. That distinction is the whole safety of
        this: every decision below (how late the occurrence is, which one comes
        next, whether it still belongs to us) is computed against ``now``, and
        one taken against a stale reading would advance the schedule past the
        very occurrence it is claiming.

        The returned moment is what lets the loop sleep to a time rather than on
        a grid; None means nothing is coming within the tick.
        """
        now = self._now()
        self._tick_seq += 1
        upcoming: datetime | None = None
        if self._stopping:
            return None
        await self._recover_lost(at_start=False)
        if self._pruned_at is None or now - self._pruned_at >= timedelta(seconds=PRUNE_EVERY_S):
            await self._prune()
        for task in await self._store.due_tasks(self._iso(now + timedelta(seconds=self._tick_s))):
            due = from_iso(task.due_at)
            if due is not None and due > now:
                # Ordered by due_at, so the first one still in the future is the
                # soonest — and so is everything after it.
                upcoming = due
                break
            if len(self._inflight) >= self._max_concurrent:
                # The rest keep their due_at and are picked up next tick; better
                # late than piling subprocesses onto a busy engine.
                break
            await self._dispatch(task, now)
        await self._deliver_notices()
        await self._write_heartbeat()
        return upcoming

    # -- runs lost with their process ------------------------------------------

    async def _recover_lost(self, *, at_start: bool) -> None:
        """Close the runs whose process is gone. Never one of our own in flight.
        Among replicas a run is lost with a replica that holds no lease, or one
        that named none; alone, every run but ours is a previous life's at
        start, and after that a run whose task's lease ran out."""
        now = self._iso()
        for run in await self._store.running_runs():
            if run.run_id in self._inflight:
                continue
            if not await self._lost(run, at_start=at_start, now=now):
                continue
            task = await self._store.get_task(run.task_id)
            again = task is not None and self._worth_retrying(task, run)
            detail = "the engine running it stopped" + ("; trying again now" if again else "")
            if await self._store.interrupt_run(run.run_id, now=now, detail=detail):
                logger.warning("task %s: run %s was lost with its engine", run.task_id, run.run_id)
                if again:
                    assert task is not None
                    await self._retry(task, run)

    def _worth_retrying(self, task: TaskRecord, run: TaskRunRecord) -> bool:
        """Whether an occurrence lost with its engine is run again: once, for a
        recurring task, while the occurrence is still inside its window and
        its next one is not yet due — a weekly report should not wait a week
        for a restart. A one-off is finished by the loss; a watch checks again
        at its own period; a retry lost too is not retried again."""
        if task.mode == MODE_WATCH or run.trigger == TRIGGERED_RETRY:
            return False
        trigger = _trigger_of(task)
        scheduled, now = from_iso(run.scheduled_at), self._now()
        if not trigger.recurring or scheduled is None or now - scheduled > grace_window(trigger, now=scheduled):
            return False
        upcoming = from_iso(task.next_run_at)
        return upcoming is not None and upcoming > now

    async def _retry(self, task: TaskRecord, run: TaskRunRecord) -> None:
        """Run the lost occurrence again, now, as a run of its own — the
        schedule untouched, since the claim that was lost advanced it already."""
        now = self._now()
        if not await self._owned(task, now):
            return
        claimed = await self._store.claim_due(
            task_id=task.id, seen_due_at=task.due_at or "",
            next_run_at=task.next_run_at, due_at=task.due_at,
            run=self._new_run(
                task, now, RUN_RUNNING, started_at=self._iso(now), trigger=TRIGGERED_RETRY,
                detail=f"again after run {run.run_id} was lost",
            ),
            owner=self._id, lease_until=self._iso(now + timedelta(seconds=self._lease_s)), now=self._iso(now),
        )
        if claimed is None:
            return  # somebody else took the task meanwhile
        logger.info("task %s: the occurrence of %s lost with run %s runs again as %s",
                    task.id, run.scheduled_at, run.run_id, claimed.run_id)
        self._spawn(task, claimed, final=False)

    async def _lost(self, run: TaskRunRecord, *, at_start: bool, now: str) -> bool:
        if self._replicas is not None and run.replica and run.replica != self._replica:
            return await self._replicas.replica_url(run.replica) is None
        if at_start or (self._replicas is not None and not run.replica):
            return True  # a previous life of this process, or a run no replica will answer for
        task = await self._store.get_task(run.task_id)
        return task is None or bool(task.lease_until and task.lease_until <= now)

    async def _owned(self, task: TaskRecord, now: datetime) -> bool:
        """Whether this replica runs ``task`` now: the application's word, or
        anyone's once nobody owned it for the grace."""
        if self._owns is None:
            return True
        due = from_iso(task.due_at) or from_iso(task.next_run_at)
        if due is not None and (now - due).total_seconds() > self._owns_grace_s:
            logger.warning("task %s: nobody owned it for %s; running here", task.id, _short(now - due))
            return True
        try:
            return bool(await self._owns(task))
        except Exception as exc:  # noqa: BLE001 - a rule that fails is a no, said in the log
            self._note_error(exc)
            logger.exception("task %s: the ownership rule failed; leaving it for another replica", task.id)
            return False

    # -- deciding what to do with a due task ---------------------------------

    async def _dispatch(self, task: TaskRecord, now: datetime) -> None:
        scheduled = self._scheduled_instant(task)
        if scheduled is None:  # unreadable row; leave it alone rather than loop
            logger.error("task %s has no readable next run", task.id)
            return
        trigger = _trigger_of(task)
        lateness = now - scheduled
        upcoming, skipped = advance_past(trigger, after=scheduled, until=now)
        next_due = _with_jitter(upcoming, task.jitter_s)

        if task.state == STATE_RUNNING:
            # claim_due already advanced the schedule, so a RUNNING task whose
            # due_at has come round again has outlasted its own period.
            await self._skip(
                task, scheduled, upcoming, next_due, now,
                status=RUN_OVERLAP, coalesced=skipped + 1,
                detail=f"the previous run has been going for {_short(lateness)}",
            )
            return

        if lateness.total_seconds() > self._fresh_slack() and self._within_startup_grace(now):
            # Gateways may still be logging in. A punctual occurrence fires
            # normally; only a late one waits, and only for a minute.
            return

        if task.mode == MODE_WATCH:
            # A late check is still a check: neither "missed" nor the grace
            # window means anything to a watch.
            await self._tick_watch(task, scheduled, upcoming, next_due, now)
            return

        # Late is later than one tick: a punctual occurrence is seen within a
        # tick of its time, and on_missed speaks only of a late one.
        late = lateness.total_seconds() > self._fresh_slack()
        grace = grace_window(trigger, now=now)
        if (late and task.on_missed == ON_MISSED_SKIP) or lateness > grace:
            why = (
                "on_missed=skip"
                if task.on_missed == ON_MISSED_SKIP
                else f"late by {_short(lateness)} (window {_short(grace)})"
            )
            await self._skip(
                task, scheduled, upcoming, next_due, now,
                status=RUN_MISSED, coalesced=skipped + 1, detail=why,
            )
            return

        if not await self._owned(task, now):
            return  # another replica's to run; the task stays due for its tick
        run = await self._store.claim_due(
            task_id=task.id,
            seen_due_at=task.due_at or "",
            next_run_at=to_iso(upcoming),
            due_at=to_iso(next_due),
            run=self._new_run(
                task, scheduled, RUN_RUNNING, started_at=self._iso(now),
                trigger=TRIGGERED_CATCHUP if late else TRIGGERED_SCHEDULE,
                coalesced=skipped + 1,
            ),
            owner=self._id,
            lease_until=self._iso(now + timedelta(seconds=self._lease_s)),
            now=self._iso(now),
        )
        if run is None:
            return  # somebody else took this occurrence
        # The last occurrence of a one-shot: the task is finished once this
        # run ends, whatever the record read before the claim said.
        self._spawn(task, run, final=upcoming is None)

    async def _skip(
        self, task: TaskRecord, scheduled: datetime, upcoming: datetime | None,
        next_due: datetime | None, now: datetime, *, status: str, coalesced: int, detail: str,
    ) -> None:
        run = self._new_run(
            task, scheduled, status, started_at="", finished_at=self._iso(now),
            coalesced=coalesced, detail=detail,
        )
        wrote = await self._store.record_skip(
            task_id=task.id, seen_due_at=task.due_at or "", run=run,
            next_run_at=to_iso(upcoming), due_at=to_iso(next_due), now=self._iso(now),
            done=upcoming is None and status != RUN_OVERLAP,
        )
        if wrote:
            logger.info("task %s %s: %s", task.id, status, detail)

    # -- a watch: ask, and run a turn only when the answer is yes -----------------

    async def _tick_watch(
        self, task: TaskRecord, scheduled: datetime, upcoming: datetime | None,
        next_due: datetime | None, now: datetime,
    ) -> None:
        verdict = await self._watch_verdict(task, now)
        if isinstance(verdict, WatchPending):
            # No row: a check that found nothing is not an occurrence anyone
            # needs to read about. The schedule simply moves to the next period.
            await self._store.reschedule(
                task.id, next_run_at=to_iso(upcoming), due_at=to_iso(next_due), now=self._iso(now)
            )
            return
        # Done or gone: this is the watch's last occurrence, so the schedule
        # ends with the claim — the run row is the history.
        if not await self._owned(task, now):
            return
        run = await self._store.claim_due(
            task_id=task.id, seen_due_at=task.due_at or "", next_run_at=None, due_at=None,
            run=self._new_run(task, scheduled, RUN_RUNNING, started_at=self._iso(now)),
            owner=self._id,
            lease_until=self._iso(now + timedelta(seconds=self._lease_s)),
            now=self._iso(now),
        )
        if run is None:
            return  # somebody else took this occurrence
        if isinstance(verdict, WatchGone):
            await self._finish(task, run, RUN_GONE, now, detail=verdict.reason[:200], final=True)
            return
        self._spawn(task, run, done=verdict)

    async def _watch_verdict(self, task: TaskRecord, now: datetime) -> Watched:
        """What the watch found this period: the hook's answer, the scheduler's
        own when the watch has expired, and "gone" when nobody is there to ask.
        A hook that raises is noted and asked again next period."""
        expires = from_iso(task.expires_at or None)
        if expires is not None and now >= expires:
            return WatchDone(EventReport(
                source=SCHEDULER_SOURCE,
                text=f"nothing happened to {task.watch_key} by {task.expires_at}; the watch has ended",
            ))
        if self._watches is None:
            return WatchGone("no watch hook is wired into this engine")
        try:
            return await asyncio.wait_for(
                self._watches.check(task.agent, task.watch_key), WATCH_CHECK_TIMEOUT_S
            )
        except TimeoutError as exc:
            self._note_error(exc)
            logger.warning(
                "task %s: the watch hook did not answer for %s within %.0fs; asking again next period",
                task.id, task.watch_key, WATCH_CHECK_TIMEOUT_S,
            )
            return WatchPending()
        except Exception as exc:
            self._note_error(exc)
            logger.exception("task %s: the watch hook failed for %s", task.id, task.watch_key)
            return WatchPending()

    # -- running one occurrence ----------------------------------------------

    def _spawn(
        self, task: TaskRecord, run: TaskRunRecord, *, done: WatchDone | None = None, final: bool = False,
    ) -> None:
        worker = asyncio.create_task(
            self._execute(task, run, done=done, final=final or done is not None), name=f"sched:{run.run_id}",
        )
        self._inflight[run.run_id] = worker
        worker.add_done_callback(lambda _: self._inflight.pop(run.run_id, None))

    async def _execute(
        self, task: TaskRecord, run: TaskRunRecord, *, done: WatchDone | None = None, final: bool = False,
    ) -> None:
        deadline = float(task.deadline_s or self._run_deadline_s)
        started = self._now()
        work = asyncio.create_task(self._perform(task, done=done), name=f"sched-work:{run.run_id}")
        try:
            status, detail, result = await asyncio.wait_for(asyncio.shield(work), deadline)
        except TimeoutError:
            # Not cancelled on purpose: cancelling mid-prompt leaves the runtime
            # session in an unknown state, and in turn mode the reply still
            # belongs in the conversation. We stop WAITING, and say so.
            work.add_done_callback(
                lambda finished: logger.info(
                    "task %s: run %s finished after its deadline (%s)",
                    task.id, run.run_id, _outcome_of(finished),
                )
            )
            await self._finish(task, run, RUN_DEADLINE, started,
                               detail=f"still running after {deadline:.0f}s", final=final)
            return
        except asyncio.CancelledError:
            work.cancel()
            await self._finish(task, run, RUN_CANCELLED, started,
                               detail="the engine was shutting down", final=final)
            raise
        except Exception as exc:  # a bug in the dispatch path, not in the turn
            logger.exception("task %s: run %s crashed", task.id, run.run_id)
            await self._finish(task, run, RUN_ERROR, started,
                               detail=f"{type(exc).__name__}: {exc}"[:200], final=final)
            return
        await self._finish(task, run, status, started, detail=detail, result=result,
                           final=final)

    async def _perform(
        self, task: TaskRecord, *, done: WatchDone | None = None
    ) -> tuple[str, str, object | None]:
        """Do the work; return (status, detail, result). Only the dispatch
        failures are caught here — a turn reports its own ending. ``done`` is
        what a watch found: the turn then carries its report and runs under
        the scope the application gave."""
        if task.mode == MODE_PROMPT:
            try:
                result = await self._prompts.run_prompt(task.agent, task.prompt)
            except DispatchError as exc:
                return RUN_NO_AGENT, str(exc)[:200], None
            text = (result.text or "").strip()
            if not text:
                return RUN_EMPTY, "the run produced no text", result
            await self._notifier.deliver(
                task.agent, channel_id=task.channel_id,
                conversation_id=task.conversation_id, kind=task.kind, text=text,
            )
            return RUN_OK, "", result

        if done is not None:
            # A watch: the report is the event, and the scope came with it.
            event, scope, text = done.event, done.turn, task.prompt
        else:
            # A task's own text is the model's words at the time it was set,
            # not the person's now: quoted as data, with who set it and when.
            event = EventReport(source=SCHEDULER_SOURCE, text=task.prompt, label=_task_label(task))
            text = f"Scheduled task {task.name!r} is due: do what it says."
            scope = None
            if self._turn_hook is not None:
                asked = await self._turn_hook.before_turn(task)
                if isinstance(asked, TurnRefused):
                    return RUN_REFUSED, asked.text[:500], asked
                scope = asked
        try:
            outcome = (await self._dispatcher.run_turn(
                TurnRequest(
                    agent=task.agent, channel_id=task.channel_id,
                    conversation_id=task.conversation_id, kind=task.kind,
                    text=text, message_id=f"sched-{secrets.token_hex(6)}",
                    user_id=task.created_by,
                    username=task.created_by_username or "scheduler",
                    event=event, turn=scope, task_id=task.id,
                )
            )).outcome
        except ConversationBusy as exc:
            return RUN_BUSY, str(exc)[:200], None
        except DispatchError as exc:
            return RUN_NO_AGENT, str(exc)[:200], None
        return _STATUS_BY_OUTCOME.get(outcome, RUN_ERROR), "", None

    async def _finish(
        self, task: TaskRecord, run: TaskRunRecord, status: str, started: datetime,
        *, detail: str = "", result: object | None = None, final: bool = False,
    ) -> None:
        retry: datetime | None = None
        busy_since = ""
        if status == RUN_BUSY:
            # The conversation was taken: not the task's fault. Try again a
            # little later while the occurrence is still worth running; past
            # its window it was missed, and says why. The window is the
            # occurrence's, measured from the first attempt that found the
            # conversation busy — a retry is the same occurrence again, and
            # measured from itself would start the window over every time.
            scheduled = from_iso(task.busy_since) or from_iso(run.scheduled_at) or started
            retry = self._now() + timedelta(seconds=self._busy_retry_s)
            if retry - scheduled <= grace_window(_trigger_of(task), now=scheduled):
                detail = f"the conversation had a turn running; trying again at {self._iso(retry)}"
                busy_since = self._iso(scheduled)
            else:
                status, retry = RUN_MISSED, None
                detail = f"the conversation stayed busy for {_short(self._now() - scheduled)}"
        refused = result if isinstance(result, TurnRefused) else None
        if refused is not None:
            result = None  # the refusal is not an answer: nothing was said
        failed = status not in _SUCCEEDED and status not in _ENDED
        if refused is not None and not refused.final:
            # Refused for now, not for good: this occurrence is skipped and the
            # schedule goes on — counted, so a task the check never lets
            # through pauses and says so instead of skipping in silence.
            failed = True
        # One more failure would reach the cap: stop burning turns on a task that
        # is plainly broken, and say so once.
        paused = failed and task.consecutive_failures + 1 >= self._max_failures
        # ``final``: this was the task's last occurrence (a one-shot's, a watch
        # that found its answer, a turn the application refused for good),
        # whatever the record read before the claim said about a next run.
        final = final or (status == RUN_REFUSED and (refused is None or refused.final))
        release = STATE_PAUSED if paused else STATE_DONE if final else STATE_IDLE
        if retry is not None:
            # Written while the task is still claimed: a tick in between sees
            # a running task, not a due one.
            release = STATE_IDLE
            await self._store.reschedule(
                task.id, next_run_at=to_iso(retry), due_at=to_iso(retry), now=self._iso(),
            )
        if self._telemetry is not None:
            try:
                self._telemetry.record(TaskRan(
                    agent=task.agent, task=task.name, outcome=status,
                    duration_s=(self._now() - started).total_seconds(),
                ))
            except Exception:  # noqa: BLE001 - telemetry must never cost the run
                logger.warning("telemetry failed to record a task run", exc_info=True)
        await self._store.complete_run(
            run_id=run.run_id, task_id=task.id, status=status,
            finished_at=self._iso(), detail=detail,
            duration_ms=int((self._now() - started).total_seconds() * 1000),
            reply_chars=len(getattr(result, "text", "") or ""),
            tool_calls=len(getattr(result, "tool_calls", ()) or ()),
            failed=failed, release_state=release, busy_since=busy_since,
        )
        if paused:
            logger.warning(
                "task %s paused after %d failures in a row", task.id, self._max_failures
            )
        logger.info("task %s run %s: %s %s", task.id, run.run_id, status, detail)
        # Say it now rather than on the next tick: a run finishing at 09:00:01
        # should not have its failure announced twenty seconds later. The tick's
        # own sweep stays as the catch-up for anything this misses.
        await self._deliver_notices()

    # -- telling the user ----------------------------------------------------

    async def _deliver_notices(self) -> None:
        """Terminal runs nobody has been told about yet. Driven off the store
        rather than the run itself, so a notice owed by a crashed engine is still
        delivered by the next one."""
        for run in await self._store.unnotified_runs():
            task = await self._store.get_task(run.task_id)
            text = _notice_for(task, run, paused_at=self._max_failures)
            if not await self._store.claim_notice(run.run_id):
                continue  # another replica is saying it
            if task is not None and text:
                try:
                    await self._notifier.announce(
                        run.agent, channel_id=task.channel_id,
                        conversation_id=task.conversation_id, kind=task.kind, text=text,
                        task=task, run=run,
                    )
                except Exception:
                    logger.warning("could not deliver the notice for run %s",
                                   run.run_id, exc_info=True)
                    await self._store.unclaim_notice(run.run_id)

    # -- bookkeeping ---------------------------------------------------------

    async def _write_heartbeat(self) -> None:
        nxt = await self._store.peek_next()
        held = await self._store.count_tasks()
        await self._store.write_heartbeat(  # type: ignore[attr-defined]
            SchedulerHeartbeat(
                scheduler_id=self._id, pid=os.getpid(), version=self._version,
                started_at=self._iso(self._started_at), last_tick_at=self._iso(),
                tick_seq=self._tick_seq, interval_s=self._tick_s,
                next_wake_at=nxt.next_run_at if nxt else None,
                next_task_id=nxt.id if nxt else "",
                next_task_name=nxt.name if nxt else "",
                running_count=len(self._inflight), tasks_total=held,
                last_error=self._last_error, last_error_at=self._last_error_at,
            )
        )

    def _note_error(self, exc: Exception) -> None:
        self._last_error = f"{type(exc).__name__}: {exc}"[:200]
        self._last_error_at = self._iso()

    def _iso(self, moment: datetime | None = None) -> str:
        return to_iso(moment or self._now()) or ""

    def _sleep_for(self, upcoming: datetime | None) -> float:
        """How long to wait before the next pass.

        A tick is a CEILING, not a step: when something falls due sooner the loop
        wakes for it instead, which is what makes a task run in its own second
        rather than on the next multiple of the tick.

        Both bounds carry weight. Never longer than a tick, because the heartbeat
        is written per pass and the liveness verdict that reads it is sized in
        ticks — a longer sleep would make an alive scheduler look stale. Never
        shorter than the floor, because an occurrence that is already overdue (a
        backlog past ``max_concurrent``, a task whose turn outlasts its period)
        would otherwise spin this loop as fast as the store can answer.
        """
        if upcoming is None:
            return self._tick_s
        remaining = (upcoming - self._now()).total_seconds()
        return min(self._tick_s, max(_MIN_SLEEP_S, remaining))

    def _fresh_slack(self) -> float:
        """How late an occurrence may be and still count as punctual: one tick
        plus the task's own smear, since neither is a delay anyone chose."""
        return self._tick_s + 1.0

    def _within_startup_grace(self, now: datetime) -> bool:
        return (now - self._started_at).total_seconds() < self._startup_grace_s

    @staticmethod
    def _scheduled_instant(task: TaskRecord) -> datetime | None:
        return from_iso(task.next_run_at)

    def _new_run(
        self, task: TaskRecord, scheduled: datetime, status: str, *,
        started_at: str = "", finished_at: str = "", trigger: str = TRIGGERED_SCHEDULE,
        coalesced: int = 1, detail: str = "",
    ) -> TaskRunRecord:
        return TaskRunRecord(
            run_id=f"run_{secrets.token_hex(6)}", task_id=task.id, agent=task.agent,
            scheduled_at=self._iso(scheduled), started_at=started_at,
            finished_at=finished_at, status=status, trigger=trigger, owner=self._id,
            duration_ms=0, detail=detail, reply_chars=0, tool_calls=0,
            coalesced=max(1, coalesced), notified=0, replica=self._replica,
        )


# -- pure helpers --------------------------------------------------------------


def _trigger_of(task: TaskRecord) -> Trigger:
    anchor = from_iso(task.anchor_at) or utc_now()
    return Trigger(
        kind=task.trigger_kind, spec=task.trigger_spec, anchor_at=anchor,
        interval_s=task.interval_s, cron_expr=task.cron_expr, timezone=task.timezone,
    )


def _task_label(task: TaskRecord) -> str:
    """How the task's text is headed in the prompt: whose task, set when."""
    who = task.created_by_username or task.created_by
    return f"scheduled task «{task.name}»" + (f" set by {who}" if who else "") + (f" at {task.created_at}" if task.created_at else "")


def _with_jitter(moment: datetime | None, jitter_s: int) -> datetime | None:
    return moment + timedelta(seconds=jitter_s) if moment is not None else None


def _short(delta: timedelta) -> str:
    """A duration a person can read at a glance."""
    seconds = int(abs(delta.total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d{(seconds % 86400) // 3600:02d}h"


def _outcome_of(finished: asyncio.Task) -> str:
    if finished.cancelled():
        return "cancelled"
    error = finished.exception()
    return f"{type(error).__name__}: {error}" if error else "finished"


def _notice_for(
    task: TaskRecord | None, run: TaskRunRecord, *, paused_at: int
) -> str:
    """What to tell the user about a finished run, or "" to stay quiet.

    Quiet on success unless asked otherwise, and quiet about the failures the
    turn itself already reported in the conversation — the point is that a
    failure is never silent, not that it is said twice."""
    if task is None:  # the task was deleted while its run was in flight
        return ""
    if task.notify == NOTIFY_NEVER:
        return ""
    label = f"«{task.name}»"
    if run.status in _SUCCEEDED:
        return f"⏰ Scheduled task {label} ran." if task.notify == NOTIFY_ALWAYS else ""
    if task.mode != MODE_PROMPT and run.status in _FLOW_REPORTED:
        return ""  # the reply (or the failure notice) is already in this thread
    if run.status == RUN_BUSY:
        return ""  # tried again shortly; the person hears when it ran or was missed

    reasons = {
        RUN_MISSED: f"⏰ Scheduled task {label} did not run: {run.detail}.",
        RUN_OVERLAP: f"⏰ Scheduled task {label} was skipped: {run.detail}.",
        RUN_DEADLINE: f"⏰ Scheduled task {label} hit its time limit: {run.detail}.",
        RUN_INTERRUPTED: f"⏰ Scheduled task {label} was cut short: {run.detail}.",
        RUN_NO_AGENT: f"⏰ Scheduled task {label} could not start: {run.detail}.",
        RUN_CANCELLED: f"⏰ Scheduled task {label} was cancelled: {run.detail}.",
        RUN_STOPPED: f"⏰ Scheduled task {label} was stopped by a person before it finished.",
        RUN_GONE: f"⏰ Watch {label} ended: {run.detail}.",
        RUN_REFUSED: f"⏰ Scheduled task {label} will not run: {run.detail}",
    }
    text = reasons.get(run.status, f"⏰ Scheduled task {label} failed: {run.detail or run.status}.")
    if task.state == STATE_PAUSED and task.consecutive_failures >= paused_at:
        text += (
            # No command named here: which one resumes a task belongs to the
            # application's CLI, not to the library. The id is what the operator
            # needs whichever surface they use to do it.
            f"\nPaused after {paused_at} failures in a row — it will not run "
            f"again until you resume it (task {task.id})."
        )
    return text
