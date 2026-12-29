# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Confining a child process: with Landlock, or in a gVisor sandbox.

A process this library starts for an agent is handed only the paths it
needs: what it may read, what it may write, which existing files it may
rewrite, where it may only make directories — and, when the scope names
ports, the TCP ports it may connect to (or, with ``no_tcp``, none). Everything
else is out of reach. That is the scope, and it is the same whatever holds the
process to it; what holds it is the mechanism:

* ``Landlock`` — rules the kernel applies to the process itself
  (``launcher.py``, which the child runs before it becomes the real command).
  What is not named is refused, other processes' environments in ``/proc``
  and, with ports named, every other TCP port included. The process still
  speaks to this machine's kernel.
* ``GVisor`` — a sandbox of its own (``gvisor_launcher.py``): the process
  speaks to gVisor's kernel, not this machine's, and what is not named does
  not exist for it. The network is the sandbox's own: the internet, and of
  this machine only the loopback ports the process was meant to reach.

Plain OS machinery: nothing here knows an agent, a runtime or an application.
"""

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Literal, get_args
from urllib.parse import urlsplit

from crucible.confinement import gvisor_launcher
from crucible.confinement.launcher import (
    CONNECT_TCP,
    MKDIR_ONLY,
    NET_ABI,
    NO_TCP,
    READABLE,
    WRITABLE,
    WRITABLE_FILE,
    landlock_abi,
)

LAUNCHER_PATH = Path(__file__).with_name("launcher.py")
GVISOR_LAUNCHER_PATH = Path(__file__).with_name("gvisor_launcher.py")

MechanismName = Literal["landlock", "gvisor"]
MECHANISMS: tuple[str, ...] = get_args(MechanismName)
GVisorNetwork = Literal["sandbox", "host"]
GVISOR_NETWORKS: tuple[str, ...] = get_args(GVisorNetwork)

__all__ = [
    "GVISOR_LAUNCHER_PATH",
    "GVISOR_NETWORKS",
    "LAUNCHER_PATH",
    "MECHANISMS",
    "NET_ABI",
    "GVisor",
    "Landlock",
    "GVisorNetwork",
    "Mechanism",
    "MechanismName",
    "MechanismUnavailable",
    "ProcessScope",
    "check_mechanism",
    "confined_command",
    "inside_gvisor",
    "landlock_abi",
    "loopback_port",
    "url_port",
]


@dataclass(frozen=True)
class ProcessScope:
    """What one process may touch. Paths only; anything not named is denied."""

    # Read and execute beneath these.
    readable: tuple[Path, ...] = ()
    # Read, write, create and remove beneath these.
    writable: tuple[Path, ...] = ()
    # Existing files that may be read and rewritten in place, not created.
    writable_files: tuple[Path, ...] = ()
    # Directories where subdirectories may be made and removed, and nothing
    # else written — room for a lock directory, none for a planted file.
    mkdir_only: tuple[Path, ...] = ()
    # TCP ports the process may connect to, at any address; binding one is
    # refused. Empty = the network is not restricted at all.
    tcp_ports: tuple[int, ...] = ()
    # No TCP at all: nothing connected to, nothing bound. Exclusive of
    # ``tcp_ports``.
    no_tcp: bool = False
    # Variables the process should see, for the paths above to be the ones it
    # uses (its own TMPDIR, its own HOME).
    env: dict[str, str] = field(default_factory=dict)
    # Ports on this machine's loopback the process is meant to reach — the
    # application's own services (a tool server, say) and the ones named for
    # it. A mechanism that gives the process a network of its own (gVisor)
    # carries these to it and nothing else of this machine, whether or not
    # ``tcp_ports`` restricts anything; under Landlock they are among the
    # ports it may connect to wherever ``tcp_ports`` restricts.
    loopback_ports: tuple[int, ...] = ()


class MechanismUnavailable(Exception):
    """This machine cannot hold a process the way a mechanism would; the
    message says why."""


def _rules(scope: ProcessScope) -> list[str]:
    """The scope's paths as launcher options — the two launchers name them alike."""
    rules: list[str] = []
    for option, paths in (
        (READABLE, scope.readable),
        (WRITABLE, scope.writable),
        (WRITABLE_FILE, scope.writable_files),
        (MKDIR_ONLY, scope.mkdir_only),
    ):
        for path in paths:
            rules += [option, str(path)]
    return rules


@dataclass(frozen=True)
class Landlock:
    """Rules the kernel applies to the process. A kernel without Landlock
    runs the command as it is, and the launcher says so: whoever starts it
    decides beforehand whether that is acceptable (``check_available``)."""

    name: ClassVar[MechanismName] = "landlock"
    # Whether a process this cannot hold is not started at all, rather than
    # run as it is.
    fails_closed: ClassVar[bool] = False
    # Whether the process is its sandbox's root (user id 0) inside.
    root_inside: ClassVar[bool] = False

    def launcher_command(self, scope: ProcessScope, command: list[str], *, python: str = sys.executable) -> list[str]:
        """``command`` behind the launcher that holds it to ``scope``.
        ``-I -S``: no user site, no PYTHON* variables, no site import — the
        launcher needs only the standard library, and starts faster without it."""
        rules = _rules(scope)
        # Unrestricted stays unrestricted: a port alone would be a restriction.
        ports = dict.fromkeys((*scope.tcp_ports, *scope.loopback_ports)) if scope.tcp_ports else ()
        for port in ports:
            rules += [CONNECT_TCP, str(port)]
        if scope.no_tcp:
            rules.append(NO_TCP)
        return [python, "-I", "-S", str(LAUNCHER_PATH), *rules, "--", *command]

    def check_available(self) -> None:
        """Raise ``MechanismUnavailable`` where this machine cannot hold a
        process this way."""
        if not landlock_abi():
            raise MechanismUnavailable("this kernel has no Landlock")

    def described(self) -> str:
        abi = landlock_abi()
        return f"Landlock ABI {abi}" if abi else "no Landlock"


@dataclass(frozen=True)
class GVisor:
    """A gVisor sandbox per process, started without root.

    ``program`` is ``runsc``; ``work_dir`` is where each sandbox keeps its
    description and state while it runs — the environment of its process
    among them, so a directory of this user's alone. ``network``: ``sandbox``
    is gVisor's own network stack (the internet, and of this machine the
    scope's ``loopback_ports`` on its loopback, nothing else); ``host`` is
    this machine's network as it is, no port restricted.
    ``dns``: the name servers a sandbox with its own network is told, when
    this machine's are on its loopback.
    """

    work_dir: Path
    program: str = "runsc"
    platform: str = ""
    network: GVisorNetwork = "sandbox"
    dns: tuple[str, ...] = ()

    name: ClassVar[MechanismName] = "gvisor"
    fails_closed: ClassVar[bool] = True
    root_inside: ClassVar[bool] = True

    @property
    def own_network(self) -> bool:
        """Whether a sandbox's network is its own, not this machine's."""
        return self.network == gvisor_launcher.NETWORK_SANDBOX

    def launcher_command(self, scope: ProcessScope, command: list[str], *, python: str = sys.executable) -> list[str]:
        """``command`` behind the launcher that runs it in a sandbox given
        ``scope``. The programs it needs are named by their paths, found
        here: the launcher is run where the process is — in a directory an
        earlier process may have written to, and for a worker in an empty
        environment."""
        options = [gvisor_launcher.RUNSC, self._program_path(), gvisor_launcher.WORK, str(self.work_dir)]
        if self.platform:
            options += [gvisor_launcher.PLATFORM, self.platform]
        network = gvisor_launcher.NETWORK_NONE if scope.no_tcp else self.network
        options += [gvisor_launcher.NETWORK, network]
        if network == gvisor_launcher.NETWORK_SANDBOX:
            passt = shutil.which(gvisor_launcher.PASST_PROGRAM)
            if passt is not None:
                options += [gvisor_launcher.PASST, passt]
            for server in self.dns:
                options += [gvisor_launcher.DNS, server]
            for port in dict.fromkeys(scope.loopback_ports):
                options += [gvisor_launcher.LOOPBACK_PORT, str(port)]
        return [python, "-I", "-S", str(GVISOR_LAUNCHER_PATH), *options, *_rules(scope), "--", *command]

    def _program_path(self) -> str:
        """``runsc`` by its absolute path as found from here, or the name
        nobody found — which the launcher refuses."""
        found = shutil.which(self.program)
        return os.path.abspath(found) if found else self.program

    def check_available(self) -> None:
        """Raise ``MechanismUnavailable`` where no sandbox starts. Starts one
        to know: a ``runsc`` that is present and new enough can still be
        refused by this machine (no user namespaces, a security module)."""
        try:
            gvisor_launcher.check_runsc(self._program_path())
        except (gvisor_launcher.LauncherError, FileNotFoundError) as exc:
            raise MechanismUnavailable(str(exc)) from exc
        python = str(Path(sys.executable).resolve())
        trial = ProcessScope(readable=(Path(sys.base_prefix), Path(python), *_SYSTEM_LIBRARIES))
        try:
            done = subprocess.run(
                self.launcher_command(trial, [python, "-I", "-S", "-c", "pass"]),
                capture_output=True, text=True, timeout=_TRIAL_TIMEOUT_S, check=False,
                # Nothing of this process's environment: the sandbox's
                # description holds the environment it is started with.
                env={"PATH": os.environ.get("PATH", os.defpath)},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise MechanismUnavailable(f"a gVisor sandbox did not start: {exc}") from exc
        if done.returncode != 0:
            said = done.stderr.strip().splitlines()
            reason = said[-1].removeprefix(gvisor_launcher.SAID_BY) if said else f"exit code {done.returncode}"
            raise MechanismUnavailable(f"a gVisor sandbox did not start: {reason}")

    def described(self) -> str:
        release = gvisor_launcher.runsc_release(self._program_path())
        parts = [f"gVisor release {release}" if release else "gVisor", f"network: {self.network}"]
        if self.platform:
            parts.insert(1, self.platform)
        return ", ".join(parts)


Mechanism = Landlock | GVisor

# What an interpreter needs to start, wherever it is installed.
_SYSTEM_LIBRARIES = tuple(Path(p) for p in ("/usr", "/lib", "/lib64", "/etc/ld.so.cache"))
_TRIAL_TIMEOUT_S = 30.0
_LOOPBACK_NAMES = ("localhost", "127.0.0.1", "::1")


def check_mechanism(value: str) -> MechanismName:
    """``value`` as a mechanism's name, or ``ValueError`` naming the ones there are."""
    if value not in MECHANISMS:
        raise ValueError(f"{value!r} is not a confinement mechanism: one of {', '.join(MECHANISMS)}")
    return value  # type: ignore[return-value]


def confined_command(
    scope: ProcessScope,
    command: list[str],
    *,
    python: str = sys.executable,
    mechanism: Mechanism | None = None,
) -> list[str]:
    """``command`` prefixed by the launcher that holds it to ``scope`` — the
    Landlock one unless another ``mechanism`` is given."""
    return (mechanism or Landlock()).launcher_command(scope, command, python=python)


def inside_gvisor(version_file: Path = Path("/proc/version")) -> bool:
    """Whether this process itself runs in a gVisor sandbox — where the
    machine beneath is protected from it, and Landlock is not there to keep
    one of its own child processes from another."""
    try:
        return "gvisor" in version_file.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False


def url_port(value: str) -> int | None:
    """The TCP port an http or https URL is reached on — the one it names,
    else its scheme's (443, 80) — or None for anything that is not one: a
    path, a word, a URL of another scheme. Made for reading a process's
    environment, where most values are not URLs at all."""
    if not value.startswith(("http://", "https://")):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if port is not None:
        return port
    return 443 if parts.scheme == "https" else 80


def loopback_port(value: str) -> int | None:
    """The port of an http or https URL on this machine's loopback, by the
    names a sandbox's own loopback answers to as well (``localhost``,
    ``127.0.0.1``, ``::1``), or None for anything else."""
    port = url_port(value)
    if port is None:
        return None
    return port if (urlsplit(value).hostname or "") in _LOOPBACK_NAMES else None
