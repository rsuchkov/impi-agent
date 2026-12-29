# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""run_python: a program the model writes that calls the agent's tools itself.

A loop over a hundred records, a sum, a filter — done by the model one tool
call at a time, every result passes through its context and every step is a
turn of the model's. A program does it in one call and hands back only what it
computed. The program is Python as Monty runs it (``pydantic-monty``): an
interpreter of its own, with no file system, network, environment or process
of the host's unless the host gives one — and the host gives only these:

- ``await call(tool, args)`` — one of the agent's tools, through the runner's
  whole path (``ToolContext.nested``): the agent's allowlist and the
  conversation's, the gateway's capabilities, the turn's entitlements, the
  person's connections — and only tools that declare ``read_only``;
- ``await call_many(tool, [args, …])`` — the same over a list, in parallel,
  each answer ``{"ok": …}`` or ``{"error": …}`` without one failure failing all;
- ``tools()`` — the tools a call may name;
- ``await stash(value)`` and ``await unstash(stash_id)`` — the conversation's
  stash (``crucible.ports.stash``), for a value too large to hand the model.

Monty runs each program in a worker process of its own, which this module
starts through the confinement launcher where the kernel has Landlock
(``crucible.python_worker``): it may read its own binary and the system's
libraries, write nothing and open no TCP connection. The language is the boundary; Landlock is the second wall behind
it. A worker serves one program and is gone.

A result too long for the model is stashed whole and handed over cut, with
its id. A result that holds what a ``returns_untrusted`` tool returned — or a
stash entry that did — is marked as text other people wrote, the way that
tool's own result is.

Plain machinery: nothing here knows an agent, a runtime or an application.
"""

import asyncio
import contextlib
import json
import logging
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from pydantic import PositiveFloat, PositiveInt
from pydantic_monty import (
    AsyncMonty,
    CollectString,
    MontyCrashedError,
    MontyError,
    MontyTypingError,
    ResourceLimits,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from crucible.confinement import Mechanism, landlock_abi
from crucible.ports.stash import StashError
from crucible.python_worker import (
    CONFINED_WORKER,
    WorkerMissing,
    installed_command,
    worker_binary,
    worker_command_file,
)
from crucible.tools.base import NestedCalls, Tool, ToolContext, ToolError, Untrusted
from crucible.tools.registry import tool

logger = logging.getLogger(__name__)

TOOL_NAME = "run_python"
# What the description adds where the deployment checks a program's types
# before it runs (``RunPythonSettings.type_check``).
_TYPE_CHECK_NOTE = (
    "Here the program's types are checked before it runs, and one that does not type-check "
    "does not run: annotate a dict or list whose values differ in type "
    "(`counts: dict[str, Any] = {}`, with `from typing import Any`)."
)
# What a program is shown of the host: the names it calls, for the type checker.
_STUBS = '''
from typing import Any
async def call(tool: str, args: dict[str, Any] | None = None) -> Any: ...
async def call_many(tool: str, args: list[dict[str, Any]]) -> list[dict[str, Any]]: ...
def tools() -> list[dict[str, Any]]: ...
async def stash(value: Any) -> str: ...
async def unstash(stash_id: str) -> Any: ...
'''
RESULT_STASHED_NOTE = (
    "The result was longer than you are handed: `result_cut` is its start, and the whole of it is "
    "stashed under `stash_id`. To work on it, run another program that starts with "
    "`data = await unstash(\"<stash_id>\")`; to answer, compute what the person needs from it there."
)
RESULT_CUT_NOTE = (
    "The result was longer than you are handed: `result_cut` is its start. Compute what the person "
    "needs inside the program and return that instead."
)


class RunPythonSettings(BaseSettings):
    """run_python's limits (env: TOOL_RUN_PYTHON_*), loaded by the registry
    like any tool's settings."""

    model_config = SettingsConfigDict(env_prefix="TOOL_RUN_PYTHON_", env_file=".env", extra="ignore")

    # Each a positive number: a zero or a negative one in .env fails as the
    # settings load, not on the first program.
    max_calls: PositiveInt = 300  # tool calls one program may make
    parallel_calls: PositiveInt = 8  # of them at once
    timeout_s: PositiveFloat = 120.0  # the whole program, its calls' waits included
    memory_mb: PositiveInt = 256  # the interpreter's heap
    result_max_chars: PositiveInt = 16_000  # what the model is handed (and of what it printed); longer is stashed
    code_max_chars: PositiveInt = 64_000
    # What one nested call's arguments may weigh, as JSON. Checked before the
    # call waits for a slot: a program that gathers hundreds of calls must not
    # park hundreds of large copies in the engine's process meanwhile.
    call_args_max_kb: PositiveInt = 256
    # What one value a program keeps in the stash may weigh, as JSON.
    stash_max_kb: PositiveInt = 1024
    workers: PositiveInt = 4  # programs running at once across the engine
    # Check a program's types before it runs. Off by default: the interpreter
    # stops a wrong type as the program runs anyway, and the check refuses
    # ordinary code a model writes (a dict whose values differ in type).
    type_check: bool = False


@dataclass
class _Run:
    """One program's dealings with the host: what it may call, how many calls
    it has made, and whether anything it holds is text other people wrote."""

    nested: NestedCalls
    settings: RunPythonSettings
    ctx: ToolContext
    calls: int = 0
    untrusted: bool = False
    # What the engine said beside the results of the program's calls — that
    # an application's policy changed a call, say: told the model with the
    # program's answer, which is the one it reads.
    notes: list[str] = field(default_factory=list)
    slots: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self.slots = asyncio.Semaphore(self.settings.parallel_calls)

    def _count(self, n: int) -> None:
        if self.calls + n > self.settings.max_calls:
            raise RuntimeError(f"a program may make at most {self.settings.max_calls} tool calls")
        self.calls += n

    async def _one(self, name: str, args: Any) -> Any:
        if not isinstance(name, str):
            raise TypeError("the tool's name must be a string")
        if args is None:
            args = {}
        if not isinstance(args, Mapping):
            raise TypeError(f"{name}: the arguments must be a dict")
        size = len(_json(args).encode())
        if size > self.settings.call_args_max_kb * 1024:
            raise RuntimeError(
                f"{name}: the arguments weigh {-(-size // 1024)} KB, more than a call may carry "
                f"({self.settings.call_args_max_kb} KB) — pass an id or a smaller part"
            )
        async with self.slots:
            answer = await self.nested.call(name, dict(args))
        if answer.untrusted:
            self.untrusted = True
        if answer.note and answer.note not in self.notes:
            self.notes.append(answer.note)
        if answer.is_error:
            raise RuntimeError(f"{name}: {answer.error}")
        if answer.untrusted:
            return answer.result["data"]
        return answer.result

    async def call(self, name: Any, args: Any = None) -> Any:
        self._count(1)
        return await self._one(name, args)

    async def call_many(self, name: Any, batch: Any) -> list[dict[str, Any]]:
        if not isinstance(batch, list):
            raise TypeError("call_many takes a tool's name and a list of argument dicts")
        self._count(len(batch))

        async def settled(args: Any) -> dict[str, Any]:
            try:
                return {"ok": await self._one(name, args)}
            except (RuntimeError, TypeError) as exc:
                return {"error": str(exc)}

        return list(await asyncio.gather(*(settled(args) for args in batch)))

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": declared.name, "description": declared.description, "parameters": dict(declared.parameters)}
            for declared in self.nested.declared
        ]

    async def stash(self, value: Any) -> str:
        if self.ctx.stash is None:
            raise RuntimeError("this conversation has no stash")
        text = _json(value)
        size = len(text.encode())
        if size > self.settings.stash_max_kb * 1024:
            raise RuntimeError(
                f"the value weighs {-(-size // 1024)} KB, more than the stash keeps ({self.settings.stash_max_kb} KB)"
                " — keep what the answer needs"
            )
        try:
            return await self.ctx.stash.put(text, untrusted=self.untrusted)
        except StashError as exc:
            raise RuntimeError(str(exc)) from exc

    async def unstash(self, stash_id: Any) -> Any:
        if self.ctx.stash is None:
            raise RuntimeError("this conversation has no stash")
        if not isinstance(stash_id, str):
            raise TypeError("a stash id is a string")
        try:
            stashed = await self.ctx.stash.get(stash_id)
        except StashError as exc:
            raise RuntimeError(str(exc)) from exc
        self.untrusted = self.untrusted or stashed.untrusted
        return json.loads(stashed.text)


def _json(value: Any) -> str:
    """A program's value as JSON; what JSON has no word for (a date, a
    decimal, an object) as its text."""
    return json.dumps(value, ensure_ascii=False, default=str)


class _Workers:
    """The engine's one pool of workers, started on the first program."""

    def __init__(self) -> None:
        self._pool: AsyncMonty | None = None
        self._lock = asyncio.Lock()
        self._command_dir: str | None = None
        self.confined = False

    async def pool(self, settings: RunPythonSettings, mechanism: Mechanism | None = None) -> AsyncMonty:
        async with self._lock:
            if self._pool is None:
                try:
                    binary = worker_binary()
                except WorkerMissing as exc:
                    raise ToolError(str(exc)) from exc
                confined_worker = installed_command(CONFINED_WORKER)
                if mechanism is not None and mechanism.fails_closed:
                    # Held by the mechanism or not run: a worker it cannot
                    # hold fails the program rather than run it outside. The
                    # command line is this process's own file, gone with it.
                    self._command_dir = tempfile.mkdtemp(prefix="crucible-worker-")
                    binary = worker_command_file(mechanism, binary, Path(self._command_dir))
                    self.confined = True
                elif landlock_abi() and confined_worker is not None:
                    binary, self.confined = confined_worker, True
                else:
                    logger.warning(
                        "%s: %s; programs run within the interpreter's own boundary alone", TOOL_NAME,
                        "Landlock is not available" if not landlock_abi() else f"{CONFINED_WORKER} is not installed",
                    )
                pool = AsyncMonty(
                    binary_path=binary,
                    max_processes=settings.workers,
                    # One program per worker: nothing a program left behind
                    # reaches the next one.
                    max_checkouts_per_worker=1,
                    # The host's hard stop past the program's own deadline.
                    request_timeout=settings.timeout_s + 10,
                )
                await pool.__aenter__()
                self._pool = pool
            return self._pool

    async def aclose(self) -> None:
        async with self._lock:
            pool, self._pool = self._pool, None
            if pool is not None:
                with contextlib.suppress(Exception):
                    await pool.__aexit__(None, None, None)
            if self._command_dir is not None:
                shutil.rmtree(self._command_dir, ignore_errors=True)
                self._command_dir = None


@tool
class RunPython(Tool):
    name: ClassVar[str] = TOOL_NAME
    display_name: ClassVar[str] = "Run a program"
    # It calls read-only tools alone, so it changes nothing itself.
    destructive: ClassVar[bool] = False
    calls_tools: ClassVar[bool] = True
    settings_cls: ClassVar[type[BaseSettings] | None] = RunPythonSettings
    description: ClassVar[str] = (
        "Run a Python program that calls your tools itself and hand back only what it computes — for "
        "work over many records: reading a list of items one by one, counting, summing, filtering, "
        "building a table. One program instead of a call per item keeps their results out of your "
        "context. The program's last expression is its result; print() output is returned too. "
        "Inside it: `await call(tool, args)` calls one of your tools by the name and arguments you "
        "know it by and returns its result (a refusal raises RuntimeError); `await call_many(tool, "
        "[args, ...])` calls it for each item in parallel and returns a list of {\"ok\": result} or "
        "{\"error\": text}; `tools()` lists what a program may call — only tools that just read, "
        "never ones that change something, post or ask someone, and not your runtime's own tools "
        "(files, shell); `await stash(value)` keeps a large value in this conversation and returns its "
        "id, `await unstash(id)` takes it back in a later program. Top-level await works. The "
        "language is a subset of Python 3.14: no imports beyond json, re, math, statistics, decimal, "
        "datetime, collections, itertools, functools, dataclasses, asyncio (gather), no files or "
        "network, no user-defined exception classes."
    )
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "The program's source"},
        },
        "required": ["code"],
    }

    def __init__(self) -> None:
        self._workers = _Workers()

    def caption(self, args: Mapping[str, Any]) -> str | None:
        return "Running a program"

    def description_for(self, settings: BaseSettings) -> str:
        """The description, and the type check where the deployment makes it."""
        if isinstance(settings, RunPythonSettings) and settings.type_check:
            return f"{self.description} {_TYPE_CHECK_NOTE}"
        return self.description

    async def aclose(self) -> None:
        """Stop the workers; the engine calls this as it shuts down."""
        await self._workers.aclose()

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        settings = ctx.settings if isinstance(ctx.settings, RunPythonSettings) else RunPythonSettings(_env_file=None)  # type: ignore[call-arg]
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            raise ToolError("missing required string argument 'code'")
        if len(code) > settings.code_max_chars:
            raise ToolError(f"the program is {len(code)} characters; at most {settings.code_max_chars}")
        if ctx.nested is None:
            raise ToolError("programs cannot call tools here")
        run = _Run(ctx.nested, settings, ctx)
        printed = CollectString(max_bytes=max(settings.result_max_chars * 4, 4096))
        limits: ResourceLimits = {
            "max_memory": settings.memory_mb * 1024 * 1024,
            "max_feed_duration_secs": settings.timeout_s,
            # A call is a suspension; past the calls' own limit this one is the
            # interpreter's backstop.
            "max_suspensions": settings.max_calls * 2 + 1000,
        }
        pool = await self._workers.pool(settings, ctx.confinement_mechanism)
        try:
            async with asyncio.timeout(settings.timeout_s), pool.checkout(
                limits=limits, type_check=settings.type_check, type_check_stubs=_STUBS,
            ) as session:
                value = await session.feed_run(
                    code,
                    external_lookup={
                        "call": run.call, "call_many": run.call_many, "tools": run.tools,
                        "stash": run.stash, "unstash": run.unstash,
                    },
                    print_callback=printed,
                )
        # A failure quotes what the program printed and what it failed on, which
        # may be what a stranger wrote: once the program has read such text, its
        # failure is marked as the result would have been.
        except TimeoutError as exc:
            raise ToolError(
                _failed(f"the program did not finish in {settings.timeout_s:g} s", printed), untrusted=run.untrusted,
            ) from exc
        except MontyTypingError as exc:
            raise ToolError(
                "the program does not type-check, so it did not run — the check reads types as "
                "declared: a dict or list whose values differ in type needs an annotation "
                "(`counts: dict[str, Any] = {}`, with `from typing import Any`):\n"
                f"{_cut(exc.display(), 4000)}"
            ) from exc
        except MontyCrashedError as exc:
            raise ToolError(_failed(f"the program's interpreter stopped: {exc}", printed), untrusted=run.untrusted) from exc
        except MontyError as exc:
            raise ToolError(
                _failed(f"the program failed:\n{_cut(str(exc), 4000)}", printed), untrusted=run.untrusted,
            ) from exc
        result = await self._result(ctx, run, value, printed.output, settings)
        return Untrusted(result) if run.untrusted else result

    @staticmethod
    async def _result(
        ctx: ToolContext, run: _Run, value: Any, printed: str, settings: RunPythonSettings,
    ) -> dict[str, Any]:
        rendered = _json(value)
        answer: dict[str, Any] = {"calls": run.calls}
        if len(rendered) <= settings.result_max_chars:
            answer["result"] = json.loads(rendered)
        else:
            answer["result_cut"] = rendered[: settings.result_max_chars]
            stash_id = ""
            if ctx.stash is not None:
                with contextlib.suppress(StashError):
                    stash_id = await ctx.stash.put(rendered, untrusted=run.untrusted)
            if stash_id:
                answer["stash_id"] = stash_id
                answer["note"] = RESULT_STASHED_NOTE
            else:
                answer["note"] = RESULT_CUT_NOTE
        if printed:
            answer["printed"] = _cut(printed, settings.result_max_chars)
        if run.notes:
            answer["call_notes"] = run.notes
        return answer


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n… ({len(text) - limit} more characters)"


def _failed(reason: str, printed: CollectString) -> str:
    """A failure as the model reads it, with what the program printed before."""
    output = printed.output
    return f"{reason}\n\nPrinted before it stopped:\n{_cut(output, 2000)}" if output else reason
