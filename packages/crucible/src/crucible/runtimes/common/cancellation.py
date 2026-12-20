"""Telling a task's own cancellation from one it was handed.

A driver awaiting something on a turn's behalf — a person asked about a call —
sees ``CancelledError`` both when the thing it awaited was withdrawn (the turn
was stopped, and the driver answers the runtime for it) and when its own task
is being cancelled (the session closing, the process going), which it must let
go on."""

import asyncio


def is_being_cancelled() -> bool:
    """Whether the task running this is itself being cancelled — not merely
    handed the cancellation of something it awaited."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0
