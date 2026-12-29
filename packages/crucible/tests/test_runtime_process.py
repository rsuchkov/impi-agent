# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A program run for one thing it does from its command line."""

import asyncio
import sys
import time

import pytest

from crucible.runtimes.common.process import RuntimeProcess


async def _run(code: str) -> RuntimeProcess:
    return await RuntimeProcess.spawn([sys.executable, "-c", code], env={}, cwd=None, scope=None)


async def test_a_program_that_ends_well_says_nothing() -> None:
    process = await _run("import sys; sys.stdin.read(); print('done')")
    await process.finish(10.0)
    assert not process.alive


async def test_a_program_that_ends_badly_says_why() -> None:
    process = await _run("import sys; sys.exit('no such session')")
    with pytest.raises(RuntimeError, match="exit code 1.*no such session"):
        await process.finish(10.0)


async def test_a_program_that_does_not_end_is_stopped_at_the_time_given() -> None:
    process = await _run("import time; time.sleep(60)")
    began = time.monotonic()
    with pytest.raises(RuntimeError, match="did not finish"):
        await process.finish(0.3)
    assert not process.alive and time.monotonic() - began < 10


async def test_a_program_goes_with_the_caller_that_was_cancelled() -> None:
    process = await _run("import time; time.sleep(60)")
    finishing = asyncio.ensure_future(process.finish(60.0))
    await asyncio.sleep(0.1)
    finishing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await finishing
    assert not process.alive
