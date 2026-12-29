# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Waiting in a test for the thing itself, not for long enough."""

import asyncio
from collections.abc import Callable


async def wait_until(predicate: Callable[[], object], timeout: float = 2.0) -> None:
    """Return as soon as ``predicate()`` is true — what a test waits for,
    instead of a sleep long enough on a quiet machine. Fails after
    ``timeout`` seconds, which only a broken test reaches."""

    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), timeout=timeout)
