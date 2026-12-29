# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""RuntimeProcess: a runtime's program as a child of this process.

Started with the environment the driver composed and, when the application
confines its agents, under the confinement launcher; its stdio is the driver's
to speak on, its stderr is read into the log and kept in a tail so that a
process that dies says why in the error that reports it. Which program, and
what is said on the pipes, is the driver's; this is the child itself.
"""

import asyncio
import collections
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path

from crucible.confinement import Mechanism, ProcessScope, confined_command

logger = logging.getLogger(__name__)

# The drivers speak a line at a time; a tool result or a long answer can run
# past asyncio's default 64 KiB reader buffer, which would end the connection.
STREAM_LIMIT = 16 * 1024 * 1024
STDERR_TAIL_LINES = 40
STDERR_TAIL_CHARS = 1500


class RuntimeProcess:
    """A running program: its pipes and the tail of what it said on stderr."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL_LINES)
        self._stderr_task: asyncio.Task[None] | None = None
        if process.stderr is not None:
            self._stderr_task = asyncio.ensure_future(self._drain_stderr(process.stderr))

    @classmethod
    async def spawn(
        cls,
        command: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path | None,
        scope: ProcessScope | None,
        mechanism: Mechanism | None = None,
    ) -> "RuntimeProcess":
        """Start the program — through the confinement launcher when ``scope``
        says what it may touch, the one of ``mechanism`` (Landlock's unless
        another is given)."""
        argv = confined_command(scope, list(command), mechanism=mechanism) if scope is not None else list(command)
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env),
            limit=STREAM_LIMIT,
        )
        return cls(process)

    @property
    def reader(self) -> asyncio.StreamReader:
        assert self._process.stdout is not None
        return self._process.stdout

    @property
    def writer(self) -> asyncio.StreamWriter:
        assert self._process.stdin is not None
        return self._process.stdin

    @property
    def alive(self) -> bool:
        return self._process.returncode is None

    async def exit_detail(self) -> str:
        """Exit code and the retained stderr tail, for the error that reports
        the process's death; empty when nothing is known."""
        try:
            await asyncio.wait_for(self._process.wait(), timeout=2.0)
        except (asyncio.TimeoutError, ProcessLookupError):
            pass
        if self._stderr_task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._stderr_task), timeout=0.5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        parts: list[str] = []
        if self._process.returncode is not None:
            parts.append(f"exit code {self._process.returncode}")
        tail = "\n".join(self._stderr_tail).strip()
        if tail:
            parts.append("stderr: " + tail[-STDERR_TAIL_CHARS:])
        return "; ".join(parts)

    async def finish(self, timeout: float) -> None:
        """Let a program that is asked one thing do it: its input closed, its
        output read and dropped. ``RuntimeError`` when it does not end within
        ``timeout`` or ends badly; stopped in every case, a caller cancelled
        meanwhile included."""
        try:
            self.writer.close()
            async with asyncio.timeout(timeout):
                await self.reader.read()
                await self._process.wait()
            if self._process.returncode != 0:
                raise RuntimeError(await self.exit_detail())
        except TimeoutError:
            raise RuntimeError(f"did not finish in {timeout:.0f}s") from None
        finally:
            await self.end(grace=0.0)

    async def end(self, *, grace: float = 5.0) -> None:
        """Stop the process: a close of its stdin first (a runtime exits on
        EOF), then a kill when it has not left within ``grace``."""
        if self._process.stdin is not None and not self._process.stdin.is_closing():
            self._process.stdin.close()
        if self._process.returncode is None:
            try:
                await asyncio.wait_for(self._process.wait(), timeout=grace)
            except asyncio.TimeoutError:
                logger.warning("the process did not exit within %.0fs of its stdin closing; killing it", grace)
                try:
                    self._process.kill()
                except ProcessLookupError:
                    pass
                await self._process.wait()
        if self._stderr_task is not None:
            self._stderr_task.cancel()

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        while True:
            raw = await stream.readline()
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip()
            if not line:
                continue
            self._stderr_tail.append(line)
            logger.debug("stderr: %s", line)
