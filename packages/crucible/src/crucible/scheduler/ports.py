"""What the scheduler needs from the engine around it.

Narrow verbs, so the scheduler never holds a flow, a runtime, a gateway or
the presence registry — the composition root implements them over whatever it
happens to have. Between this and the store, the scheduler's whole world is
ports and rows. The turn it starts goes through ``ports.engine_turn`` —
``TurnRequest`` / ``TurnDispatcher`` — which it shares with every other way
the engine opens a turn by itself.
"""

from dataclasses import dataclass
from typing import Protocol

from crucible.ports.agent.runtime import AgentResult
from crucible.ports.chat.types import EventReport
from crucible.ports.turn import TurnScope
from crucible.store.base import TaskRecord, TaskRunRecord


class PromptRunner(Protocol):
    """Runs a prompt with no conversation and no memory — the cheap, repeatable
    kind of scheduled work. The scheduler posts the result itself."""

    async def run_prompt(self, agent: str, text: str) -> AgentResult: ...


class Notifier(Protocol):
    """Putting words in a conversation on the scheduler's behalf.

    Two verbs, for the same reason ChatClient has both: ``deliver`` carries the
    agent's own prose from a memoryless run and is rendered as a reply, while
    ``announce`` is engine chrome — why a run did not happen — and goes out
    verbatim. ``announce`` is handed the task and the run the text is about
    (its name, its creator, the application's ``data``; the run's status and
    detail), for an application that says it in words of its own: the task
    may be finished (``done``) by then, and found by nothing but its record."""

    async def deliver(
        self, agent: str, *, channel_id: str, conversation_id: str, kind: str, text: str
    ) -> None: ...

    async def announce(
        self, agent: str, *, channel_id: str, conversation_id: str, kind: str, text: str,
        task: TaskRecord, run: TaskRunRecord,
    ) -> None: ...


@dataclass(frozen=True)
class WatchPending:
    """Not yet: ask again next period."""


@dataclass(frozen=True)
class WatchDone:
    """It happened: the agent gets a turn with this report, under this scope
    (the attributes and secrets the application still holds for the person —
    nothing fresher, so the agent reports and asks rather than acts)."""

    event: EventReport
    turn: TurnScope | None = None


@dataclass(frozen=True)
class WatchGone:
    """Nothing to wait for any more — the person left, the thing watched was
    deleted, the application turned the feature off. The watch ends with a
    row in its history and no turn."""

    reason: str


Watched = WatchPending | WatchDone | WatchGone


@dataclass(frozen=True)
class TurnRefused:
    """The application will not have this task's turn run — the person who
    asked left the group, say. The task ends with a row saying so, and the
    person is told in these words."""

    text: str


class TurnHook(Protocol):
    """The application's word before a scheduled turn runs: the scope the turn
    runs under — the person proven again, their attributes and secrets as the
    application holds them now — or ``TurnRefused``. Asked right before the run,
    never earlier, so nothing of the person's is kept with the task. Not asked
    for a watch (``Watched`` carries its scope) nor a ``prompt`` task (no
    turn). One that raises fails the run, as a dispatcher's error would."""

    async def before_turn(self, task: TaskRecord) -> TurnScope | TurnRefused: ...


class WatchHook(Protocol):
    """The application's answer to "has it happened yet?", asked by the
    scheduler every period of a ``watch`` task with the task's own key — an
    opaque string the application chose when it opened the watch. Cheap by
    design: no model runs for a check, so it may be asked as often as the
    period says. One that raises is logged and asked again next period."""

    async def check(self, agent: str, watch_key: str) -> Watched: ...
