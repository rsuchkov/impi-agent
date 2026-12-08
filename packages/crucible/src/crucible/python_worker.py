"""The worker process run_python's programs run in, started confined.

Monty starts a worker by a path and hands it its own arguments, so the
confinement launcher's rules cannot ride on the command line Monty builds:
``crucible-confined-monty`` (this module's ``main``) adds them and becomes the
confined worker — its binary and the system's libraries to read, nothing to
write, no TCP. Kept apart from ``crucible.python_runs`` so a worker starts on
the confinement alone, not the tool framework and the interpreter's bindings:
Monty starts a fresh one after every program.
"""

import os
import shutil
import sys
import sysconfig
from pathlib import Path

from crucible.confinement import ProcessScope, confined_command

_LIBRARY_DIRS = ("/lib", "/lib64", "/usr/lib", "/usr/lib64", "/etc/ld.so.cache")


class WorkerMissing(RuntimeError):
    """The ``monty`` worker is not installed beside this interpreter or on PATH."""


# This package's command that starts a worker confined (pyproject's scripts).
CONFINED_WORKER = "crucible-confined-monty"


def installed_command(name: str) -> str | None:
    """A command installed beside this interpreter, else one on PATH."""
    beside = Path(sysconfig.get_path("scripts")) / name
    if beside.is_file():
        return str(beside)
    return shutil.which(name)


def worker_binary() -> str:
    """The `monty` worker pydantic-monty installed."""
    found = installed_command("monty")
    if found is None:
        raise WorkerMissing("the program interpreter (monty) is not installed here")
    return found


def worker_scope(binary: str) -> ProcessScope:
    """What a worker may touch: its own binary and the system's libraries, to
    read; nothing to write; no TCP."""
    readable = (Path(binary), *(Path(p) for p in _LIBRARY_DIRS if Path(p).exists()))
    return ProcessScope(readable=readable, no_tcp=True)


def confined_worker_command(binary: str, argv: list[str]) -> list[str]:
    """The worker's command line, through the confinement launcher."""
    return confined_command(worker_scope(binary), [binary, *argv])


def main() -> None:
    """``crucible-confined-monty``. Monty gives a worker an empty environment,
    so nothing is read from one: the worker is the one installed beside this
    interpreter."""
    command = confined_worker_command(worker_binary(), sys.argv[1:])
    os.execv(command[0], command)
