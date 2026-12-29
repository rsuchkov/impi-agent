# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The settings of scheduled and recurring work: the ticker over the task
store and its bounds, with the grouped view the engine reads them by
(``Settings.scheduler``).
"""

from __future__ import annotations

from pydantic import BaseModel

from crucible.config.base import SettingsPart


class SchedulerSettings(BaseModel):
    """The ticker over the task store. Flat env names on Settings, like the
    other groups here (SCHEDULER_TICK_S, not SCHEDULER__TICK_S)."""

    enabled: bool
    tick_s: float
    timezone: str  # IANA default for tasks that name none
    max_concurrent: int
    run_deadline_s: float
    startup_grace_s: float
    max_failures: int  # consecutive failures before a task is paused
    max_tasks_per_agent: int
    max_tasks_per_conversation: int
    drain_s: float  # at shutdown, how long a run in flight may finish before it is cancelled
    task_retention_days: int  # a finished task and its runs are kept this long


class SchedulerPart(SettingsPart):
    """The scheduler: whether it runs, how often, and how much at once."""

    # Scheduled and recurring work (env: SCHEDULER_*) — read grouped via
    # `.scheduler`. Off means the ticker never starts and no agent is offered
    # the scheduling tools; a health check then says "off", not "broken".
    scheduler_enabled: bool = True
    scheduler_tick_s: float = 20.0
    # Where "09:00" is, for tasks that do not name a zone of their own. The
    # container has no local time to inherit: it runs in UTC.
    scheduler_timezone: str = "UTC"
    scheduler_max_concurrent: int = 2  # scheduled runs at once (the runtime allows 4 sessions)
    scheduler_run_deadline_s: float = 900.0  # stop WAITING on a run after this
    scheduler_startup_grace_s: float = 60.0  # let the gateways log in before catching up
    scheduler_max_failures: int = 5  # then pause the task and say so
    scheduler_max_tasks_per_agent: int = 50
    scheduler_max_tasks_per_conversation: int = 20
    scheduler_drain_s: float = 0.0  # 0 = cancel runs in flight at once, as before
    scheduler_task_retention_days: int = 30  # a finished one-off stays listed this long, then goes with its runs

    @property
    def scheduler(self) -> SchedulerSettings:
        return SchedulerSettings(
            enabled=self.scheduler_enabled,
            tick_s=self.scheduler_tick_s,
            timezone=self.scheduler_timezone,
            max_concurrent=self.scheduler_max_concurrent,
            run_deadline_s=self.scheduler_run_deadline_s,
            startup_grace_s=self.scheduler_startup_grace_s,
            max_failures=self.scheduler_max_failures,
            max_tasks_per_agent=self.scheduler_max_tasks_per_agent,
            max_tasks_per_conversation=self.scheduler_max_tasks_per_conversation,
            drain_s=self.scheduler_drain_s,
            task_retention_days=self.scheduler_task_retention_days,
        )
