# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Run a command inside a gVisor sandbox of its own, and clean up after it.

    python3 -I -S gvisor_launcher.py --runsc PROGRAM --work DIR \
        [--platform NAME] [--network sandbox|host|none] [--passt PATH] \
        [--dns ADDRESS …] [--readable PATH …] [--writable DIR …] \
        [--writable-file FILE …] [--mkdir-only DIR …] [--loopback-port PORT …] \
        -- COMMAND [ARGS…]

The command runs under ``runsc`` (gVisor), started without root: its system
calls are served by gVisor's own kernel, not the host's, and of the host's
files it sees the paths named and nothing else — what is not named does not
exist for it, the process table included. The command's standard streams are
this process's own, and so are its environment and its working directory.

Unlike the Landlock launcher this one stays: it is the sandbox's parent, it
has ``runsc`` deliver a signal it is sent to the command, removes what the
sandbox left when it ends and exits with the command's status. Nothing is
ever run outside a sandbox. What this launcher refuses — a ``runsc`` that is
missing or too old, a network it cannot give — it says on stderr after
``confinement:``, with status 126; a ``runsc`` that starts and cannot make a
sandbox says so in its own words, with its own status.

The network. ``sandbox`` (the default) is gVisor's own network stack: the
command reaches the internet and nothing of this machine — not its loopback,
not its own addresses. A port this machine serves on its loopback and the
command was meant to reach (``--loopback-port``: the application's tool
server, say) is carried to it: this process listens on a unix socket that is
mounted into the sandbox, and a forwarder there — this same file, run with
``--forward`` — listens on ``127.0.0.1:PORT`` and passes each connection over
the socket, so a URL the command was given still works. It needs ``passt``.
``runsc`` and ``passt`` are named by their paths (``--runsc``, ``--passt``),
found by whoever starts this: this process runs in a directory an earlier
sandbox may have written to, and looks for nothing there. ``host`` is this machine's network as it is,
loopback and all; ``none`` is no network.

The names a sandbox resolves: its own ``resolv.conf``, written from
``--dns`` or from this machine's resolvers that are not on its loopback
(a stub at 127.0.0.53 cannot be reached from the sandbox).

Self-contained on purpose: standard library only, no imports from the package
it ships in, runnable by path.
"""

import contextlib
import ctypes
import errno
import fcntl
import ipaddress
import json
import os
import re
import resource
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

RUNSC = "--runsc"
WORK = "--work"
PLATFORM = "--platform"
NETWORK = "--network"
PASST = "--passt"
DNS = "--dns"
READABLE = "--readable"
WRITABLE = "--writable"
WRITABLE_FILE = "--writable-file"
MKDIR_ONLY = "--mkdir-only"
LOOPBACK_PORT = "--loopback-port"
FORWARD = "--forward"
SINGLE_OPTIONS = (RUNSC, WORK, PLATFORM, NETWORK, PASST)
REPEATED_OPTIONS = (DNS, READABLE, WRITABLE, WRITABLE_FILE, MKDIR_ONLY, LOOPBACK_PORT)

NETWORK_SANDBOX, NETWORK_HOST, NETWORK_NONE = "sandbox", "host", "none"
NETWORKS = (NETWORK_SANDBOX, NETWORK_HOST, NETWORK_NONE)
# What carries a sandbox's own network out of this machine.
PASST_PROGRAM = "passt"
# How every line this launcher says of itself begins, and its status when it
# started nothing — the Landlock launcher's too.
SAID_BY = "confinement: "
REFUSED = 126

# The first release with the fixes for the escape published in December 2026
# (three faults in the systrap platform). An older runsc is refused.
MIN_RELEASE = 20261130
_RELEASE = re.compile(r"release-(\d{8})")

# The sandbox's own: gVisor serves these itself, and a host path beneath one
# is never mounted over them.
_VIRTUAL = ("/proc", "/dev", "/sys")
# Where the socket to this machine's loopback is inside the sandbox.
_LOOPBACK_DIR = "/run/host-loopback"
_LOOPBACK_SOCKET = "socket"
RESOLVER_CONFIG = "/etc/resolv.conf"
# systemd-resolved's list of the real resolvers, beside its stub's.
_UPSTREAM_RESOLVERS = "/run/systemd/resolve/resolv.conf"
_LOOPBACK_ADDRESSES = ("127.0.0.1", "::1")
_PR_SET_PDEATHSIG = 1
# What runsc (and the passt it starts) is run with, outside the sandbox: not
# the command's environment, whose HOME and TMPDIR are directories a sandbox
# writes. The command's own comes to it in the sandbox's description.
_OWN_ENV = {"PATH": os.defpath}
_PUMP_BYTES = 65536
# A sandbox's directory in the work directory: the launcher's process id and
# eight hex digits. Its launcher holds a lock on the file in it for as long
# as it lives.
_BUNDLE_NAME = re.compile(r"\d+-[0-9a-f]{8}")
_BUNDLE_LOCK = "lock"
# A directory this young may be one whose launcher has not taken its lock yet.
_UNLOCKED_GRACE_S = 30.0


class LauncherError(Exception):
    """Why no sandbox was started; its text is what stderr says."""


# -- the command line ---------------------------------------------------------------


def parse_command_line(argv: Sequence[str]) -> tuple[dict[str, str], dict[str, list[str]], list[str]]:
    """``argv`` as the options given once, the options given many times, and
    the command."""
    if "--" not in argv:
        raise LauncherError("no command: expected `--` and a command after the options")
    cut = list(argv).index("--")
    options, command = list(argv[:cut]), list(argv[cut + 1 :])
    if not command:
        raise LauncherError("no command after `--`")
    if len(options) % 2:
        raise LauncherError(f"{options[-1]} has no value")
    single: dict[str, str] = {}
    repeated: dict[str, list[str]] = {name: [] for name in REPEATED_OPTIONS}
    for name, value in zip(options[::2], options[1::2], strict=True):
        if name in SINGLE_OPTIONS:
            single[name] = value
        elif name in REPEATED_OPTIONS:
            repeated[name].append(value)
        else:
            raise LauncherError(f"unknown option {name!r}")
    return single, repeated, command


# -- runsc ---------------------------------------------------------------------------


def runsc_release(program: str) -> int | None:
    """The date in ``runsc --version`` (``release-20261228.0`` → 20261228),
    or None when the program does not answer with one."""
    try:
        done = subprocess.run(
            [program, "--version"], capture_output=True, text=True, timeout=15, check=False, env=_OWN_ENV
        )
    except (OSError, subprocess.SubprocessError):
        return None
    found = _RELEASE.search(done.stdout + done.stderr)
    return int(found.group(1)) if found else None


def check_runsc(program: str) -> str:
    """``program``, which is ``runsc`` by its absolute path, or
    ``LauncherError`` saying why it will not do. Never looked for: a name is
    one nobody found, and a relative path would be read from wherever this
    runs."""
    if not (os.path.isabs(program) and os.path.isfile(program) and os.access(program, os.X_OK)):
        raise LauncherError(f"{program} (gVisor) is not installed, or not on PATH")
    release = runsc_release(program)
    if release is None:
        raise LauncherError(f"{program} does not say which gVisor release it is")
    if release < MIN_RELEASE:
        raise LauncherError(
            f"{program} is gVisor release {release}: older than {MIN_RELEASE}, the first with the fixes "
            "for the sandbox escape published in December 2026"
        )
    return program


# -- what the sandbox sees ------------------------------------------------------------


def _beneath(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _virtual(path: str) -> bool:
    return any(_beneath(path, root) for root in _VIRTUAL)


def root_links(root: str = "/") -> dict[str, str]:
    """The top-level symbolic links of this machine (``/bin`` → ``usr/bin``,
    ``/home`` → ``var/home``): the sandbox's root is given the same, so a path
    through one means inside what it means outside."""
    links: dict[str, str] = {}
    try:
        names = os.listdir(root)
    except OSError:
        return links
    for name in names:
        path = os.path.join(root, name)
        if os.path.islink(path):
            links[name] = os.readlink(path)
    return links


def _through_root_link(path: str) -> str:
    """``path`` with a leading top-level link followed — what the sandbox's
    root, holding the same links, resolves it to."""
    parts = Path(path).parts
    if len(parts) < 2:
        return path
    head = os.path.join("/", parts[1])
    if not os.path.islink(head):
        return path
    return os.path.normpath(os.path.join(os.path.realpath(head), *parts[2:]))


def _bind(destination: str, source: str, *, writable: bool) -> dict[str, object]:
    return {
        "destination": destination,
        "type": "bind",
        "source": source,
        "options": ["rbind", "rw" if writable else "ro"],
    }


def _tmpfs(destination: str) -> dict[str, object]:
    return {"destination": destination, "type": "tmpfs", "source": "tmpfs"}


def plan_mounts(
    *,
    readable: Iterable[str] = (),
    writable: Iterable[str] = (),
    writable_files: Iterable[str] = (),
    mkdir_only: Iterable[str] = (),
) -> list[dict[str, object]]:
    """The host paths a sandbox is given, as mounts in the order they are made.

    Each path is mounted where it really is (its links resolved), and where
    it was named too when that still differs inside the sandbox. A path that
    does not exist is skipped, as is one the sandbox serves itself (``/proc``,
    ``/dev``). Rights add up as they do under the Landlock launcher: a path
    beneath a writable directory is writable whatever else names it, and a
    ``writable`` path that is a file is that file, written in place.

    A ``mkdir_only`` directory — room for a lock directory beside files that
    must not change — becomes a directory of the sandbox's own memory, with
    each thing the host's holds mounted inside it to read, where the directory
    is readable at all: the process makes and removes what it likes there, the
    host's directory never changes, and what it made is gone with it. Two
    things of the host's are left out: an empty directory — a lock someone
    holds this instant, which mounted would be a lock nobody inside could
    ever release — and a link that does not lead into what the scope reads,
    which mounted would be its target, named or not. Into what a sandbox may
    *write* a link is not followed either: whoever writes there could turn
    its target into a link of their own before the mount is made.
    """
    # destination -> (strength, mount); the strongest claim on a path wins.
    planned: dict[str, tuple[int, dict[str, object]]] = {}

    def claim(destination: str, strength: int, mount: dict[str, object]) -> None:
        held = planned.get(destination)
        if held is None or strength > held[0]:
            planned[destination] = (strength, mount)

    def places(path: str) -> list[tuple[str, str]]:
        """(destination, source) for one named path, or nothing."""
        named = os.path.normpath(path)
        if not os.path.isabs(named) or not os.path.exists(named):
            return []
        real = os.path.realpath(named)
        if _virtual(real) or _virtual(named):
            return []
        found = [(real, real)]
        as_seen = _through_root_link(named)
        if as_seen != real and not _virtual(as_seen):
            found.append((as_seen, real))
        return found

    write_roots = [
        destination for path in writable for destination, source in places(path) if os.path.isdir(source)
    ]

    def written(destination: str) -> bool:
        return any(_beneath(destination, root) for root in write_roots)

    read_roots = [destination for path in readable for destination, _ in places(path)]

    for path in readable:
        for destination, source in places(path):
            if not written(destination):
                claim(destination, 1, _bind(destination, source, writable=False))
    for path in mkdir_only:
        for destination, source in places(path):
            if written(destination) or not os.path.isdir(source):
                continue
            claim(destination, 2, _tmpfs(destination))
            if not any(_beneath(destination, root) for root in read_roots):
                continue
            for name in sorted(os.listdir(source)):
                inner, held = os.path.join(destination, name), os.path.realpath(os.path.join(source, name))
                if written(inner) or not os.path.exists(held):
                    continue
                if os.path.isdir(held) and not os.listdir(held):
                    continue
                linked = held != os.path.join(source, name)
                if linked and (written(held) or not any(_beneath(held, root) for root in read_roots)):
                    continue
                claim(inner, 1, _bind(inner, held, writable=False))
    for path in writable:
        for destination, source in places(path):
            claim(destination, 3, _bind(destination, source, writable=True))
    for path in writable_files:
        for destination, source in places(path):
            if os.path.isfile(source):
                claim(destination, 3, _bind(destination, source, writable=True))
    # Outer before inner: a mount made later lies over an earlier one.
    ordered = sorted(planned.items(), key=lambda item: (len(Path(item[0]).parts), item[0]))
    return [mount for _, (_, mount) in ordered]


def hidden_from(mounts: Sequence[dict[str, object]], kept: str) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """``mounts`` without the ones that would show something inside the
    directory ``kept``, and the empty mounts to lay over ``kept`` wherever
    the rest would show it — under its own path or under another name for a
    directory above it (a path named through a link is mounted under both).
    Told by where a mount comes from, not by where it lands."""
    shown: list[dict[str, object]] = []
    covers: dict[str, dict[str, object]] = {}
    for mount in mounts:
        if mount["type"] != "bind":
            shown.append(mount)
            continue
        source, destination = str(mount["source"]), str(mount["destination"])
        if source != kept and _beneath(source, kept):
            continue
        shown.append(mount)
        if _beneath(kept, source):
            over = os.path.normpath(os.path.join(destination, os.path.relpath(kept, source)))
            covers[over] = _tmpfs(over)
    return shown, list(covers.values())


def _mounted(mounts: Sequence[dict[str, object]], path: str) -> bool:
    return any(_beneath(path, str(mount["destination"])) for mount in mounts)


def path_links(search_path: str, mounts: Sequence[dict[str, object]]) -> dict[str, str]:
    """The commands on ``search_path`` that lead into what the sandbox is
    given from a directory it is not: ``{where the name is: what it is}``.

    A program is often on PATH as a link — a version manager's ``bin`` of
    links, a directory reached through one — and what it leads to is what a
    scope names. Outside a sandbox the link is simply followed; inside, the
    directory holding it is not there. So the name is made in the sandbox's
    root as a link to the real file, and a script that says ``env node``
    still finds it. A name leading anywhere else is left out.
    """
    links: dict[str, str] = {}
    for directory in search_path.split(os.pathsep):
        if not os.path.isabs(directory):
            continue
        seen = _through_root_link(os.path.normpath(directory))
        if _virtual(seen) or _mounted(mounts, seen):
            continue  # the sandbox sees the directory itself
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        real_directory = os.path.realpath(directory)
        for name in names:
            held = os.path.join(directory, name)
            real = os.path.realpath(held) if os.path.islink(held) else os.path.join(real_directory, name)
            where = os.path.join(seen, name)
            if real != where and where not in links and not _virtual(real) and _mounted(mounts, real):
                links[where] = real
    return links


def _link_in(rootfs: Path, where: str, target: str) -> None:
    """Make ``where`` (a path of the sandbox) a link to ``target`` in the
    root the sandbox is given — in directories of that root's own, never
    through a link out of it."""
    directory = rootfs
    *parents, name = Path(where.lstrip("/")).parts
    try:
        for part in parents:
            directory = directory / part
            if directory.is_symlink():
                return
            directory.mkdir(exist_ok=True)
        os.symlink(target, directory / name)
    except OSError:
        return


def resolvers(given: Sequence[str], *, files: Sequence[str] = (RESOLVER_CONFIG, _UPSTREAM_RESOLVERS)) -> list[str]:
    """The name servers a sandbox with a network of its own is told: the ones
    ``given``, else this machine's that are not on its loopback."""
    if given:
        return list(given)
    found: list[str] = []
    for name in files:
        try:
            lines = Path(name).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 2 or parts[0] != "nameserver":
                continue
            try:
                address = ipaddress.ip_address(parts[1].split("%")[0])
            except ValueError:
                continue
            # The sandbox's network carries IPv4 alone.
            if address.version == 4 and not address.is_loopback and parts[1] not in found:
                found.append(parts[1])
        if found:
            break
    return found


def sandbox_config(
    *,
    command: Sequence[str],
    env: dict[str, str],
    cwd: str,
    rootfs: str,
    mounts: Sequence[dict[str, object]],
) -> dict[str, object]:
    """The OCI description of the sandbox: one process, as the sandbox's own
    root holding no capability, in a root that is read-only and empty but for
    the mounts."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    files = [limit if limit != resource.RLIM_INFINITY else 1048576 for limit in (soft, hard)]
    own: list[dict[str, object]] = [
        {"destination": "/proc", "type": "proc", "source": "proc"},
        {"destination": "/dev", "type": "tmpfs", "source": "tmpfs"},
        {"destination": "/dev/shm", "type": "tmpfs", "source": "shm"},
    ]
    if not _mounted(mounts, "/tmp"):
        # Room for a program that writes to /tmp whatever TMPDIR says; the
        # sandbox's own memory, gone with it.
        own.append(_tmpfs("/tmp"))
    return {
        "ociVersion": "1.0.0",
        "process": {
            "terminal": False,
            "user": {"uid": 0, "gid": 0},
            "args": list(command),
            "env": [f"{name}={value}" for name, value in env.items()],
            "cwd": cwd,
            "capabilities": {kind: [] for kind in ("bounding", "effective", "inheritable", "permitted")},
            "noNewPrivileges": True,
            "rlimits": [{"type": "RLIMIT_NOFILE", "soft": files[0], "hard": files[1]}],
        },
        "root": {"path": rootfs, "readonly": True},
        "hostname": "sandbox",
        "mounts": [*own, *mounts],
        "linux": {"namespaces": [{"type": kind} for kind in ("pid", "ipc", "uts", "mount")]},
    }


# -- the way to this machine's loopback -----------------------------------------------


def _pump(source: socket.socket, sink: socket.socket) -> None:
    """Everything ``source`` sends, to ``sink``; then ``sink`` is told there
    is no more, and the other direction goes on until it ends too."""
    try:
        while True:
            data = source.recv(_PUMP_BYTES)
            if not data:
                break
            sink.sendall(data)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            sink.shutdown(socket.SHUT_WR)


def _join(first: socket.socket, second: socket.socket) -> None:
    """The two connections as one, until both directions have ended."""
    with first, second:
        back = threading.Thread(target=_pump, args=(second, first), daemon=True)
        back.start()
        _pump(first, second)
        back.join()


def _accepting(listener: socket.socket, handle: Callable[[socket.socket], None]) -> None:
    """Hand each connection to ``handle`` until the listener is closed. A
    connection that could not be taken this instant — no descriptor free,
    say — is one lost, not the end of the way in."""
    while True:
        try:
            connection, _ = listener.accept()
        except OSError as exc:
            if listener.fileno() < 0 or exc.errno in (errno.EBADF, errno.EINVAL, errno.ENOTSOCK):
                return
            time.sleep(0.05)
            continue
        threading.Thread(target=handle, args=(connection,), daemon=True).start()


def _connected(hosts: Sequence[str], port: int) -> socket.socket:
    """A connection to ``port`` at the first of ``hosts`` that takes one."""
    refused: OSError = OSError(errno.ECONNREFUSED, "no address to connect to")
    for host in hosts:
        try:
            target = socket.create_connection((host, port), timeout=10)
        except OSError as exc:
            refused = exc
            continue
        target.settimeout(None)
        return target
    raise refused


def serve_loopback(
    listener: socket.socket, ports: frozenset[int], *, hosts: Sequence[str] = _LOOPBACK_ADDRESSES
) -> None:
    """Outside the sandbox: each connection on ``listener`` (the unix socket)
    names a port in its first two bytes and, when that is one of ``ports``, is
    joined to it on this machine's loopback. Any other is closed unanswered."""

    def handle(connection: socket.socket) -> None:
        try:
            head = b""
            while len(head) < 2:
                more = connection.recv(2 - len(head))
                if not more:
                    connection.close()
                    return
                head += more
            (port,) = struct.unpack("!H", head)
            if port not in ports:
                connection.close()
                return
            target = _connected(hosts, port)
        except OSError:
            connection.close()
            return
        _join(connection, target)

    _accepting(listener, handle)


def bind_unix_listener(directory: str, name: str = _LOOPBACK_SOCKET) -> socket.socket:
    """A unix socket listening at ``directory/name``. Bound through the
    directory's descriptor, so a deep directory does not run past the length
    a socket's address may have."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        listener.bind(f"/proc/self/fd/{descriptor}/{name}")
    finally:
        os.close(descriptor)
    os.chmod(os.path.join(directory, name), 0o600)
    listener.listen(64)
    return listener


def forward(argv: Sequence[str]) -> int:
    """Inside the sandbox: ``SOCKET PORT … -- COMMAND``. Listens on the
    sandbox's own loopback at each port, passes every connection over the
    unix socket with the port named first, and runs the command — whose status
    is this process's, and to which a signal sent here is passed. It is the
    sandbox's first process, so a process orphaned in there is its to reap."""
    cut = list(argv).index("--")
    unix_path, ports, command = argv[0], [int(port) for port in argv[1:cut]], list(argv[cut + 1 :])

    def carry(port: int) -> Callable[[socket.socket], None]:
        def handle(connection: socket.socket) -> None:
            outside = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                outside.connect(unix_path)
                outside.sendall(struct.pack("!H", port))
            except OSError:
                connection.close()
                outside.close()
                return
            _join(connection, outside)

        return handle

    for port in ports:
        for address in _LOOPBACK_ADDRESSES:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            try:
                listener = socket.socket(family, socket.SOCK_STREAM)
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((address, port))
            except OSError as exc:
                # A sandbox without the other family's loopback is no fault.
                if family == socket.AF_INET:
                    print(
                        f"{SAID_BY}port {port} of this machine is not carried into the sandbox: {exc}",
                        file=sys.stderr,
                    )
                continue
            listener.listen(64)
            threading.Thread(target=_accepting, args=(listener, carry(port)), daemon=True).start()
    return _run_to_the_end(command, reap=True)


# -- running ---------------------------------------------------------------------------


_PASSED_ON = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class _Stopped(BaseException):
    """This launcher was told to stop before it had a command to tell."""

    def __init__(self, number: int) -> None:
        super().__init__(number)
        self.number = number


def _stop_when_told() -> None:
    """Until there is a command to pass a signal to, one ends the launcher
    the ordinary way — so what it has made by then is removed."""

    def stopped(number: int, _frame: object) -> None:
        raise _Stopped(number)

    for number in _PASSED_ON:
        signal.signal(number, stopped)


def _die_with(parent: int, prctl: Callable[..., int]) -> None:
    """In the child, before it becomes runsc: killed when the launcher dies,
    so a sandbox never outlives the one that would clean up after it — and
    not started at all when the launcher is already gone."""
    prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
    if os.getppid() != parent:
        os._exit(REFUSED)


def _run_to_the_end(
    command: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    die_with_parent: bool = False,
    reap: bool = False,
    deliver: Callable[[int], bool] | None = None,
) -> int:
    """Run ``command`` on this process's streams, pass on the signals this
    process is sent, and return its status as a shell would say it. A signal
    goes to ``command`` itself, unless ``deliver`` takes it further — to the
    process ``command`` runs for somebody — and says it did. With ``reap``,
    every other child that ends meanwhile is collected too."""
    parent = os.getpid()
    # Found before the fork: nothing is loaded in a child of a process with threads.
    prctl = ctypes.CDLL(None, use_errno=True).prctl if die_with_parent else None
    child = subprocess.Popen(  # noqa: PLW1509
        list(command), env=env, preexec_fn=(lambda: _die_with(parent, prctl)) if prctl is not None else None
    )
    ended = False

    def passed_on(number: int, _frame: object) -> None:
        if ended or (deliver is not None and deliver(number)):
            return
        with contextlib.suppress(ProcessLookupError):
            if reap:
                os.kill(child.pid, number)
            else:
                child.send_signal(number)  # not to a process already collected

    for number in _PASSED_ON:
        signal.signal(number, passed_on)
    if not reap:
        status = child.wait()
    else:
        while True:
            pid, raw = os.waitpid(-1, 0)
            if pid == child.pid:
                status = os.waitstatus_to_exitcode(raw)
                break
    ended = True
    return status if status >= 0 else 128 - status


def _held(bundle: Path) -> int:
    """The lock a launcher holds on its sandbox's directory for as long as it
    lives: the descriptor, kept open."""
    descriptor = os.open(bundle / _BUNDLE_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    return descriptor


def sweep(work: Path, *, now: float | None = None) -> None:
    """Remove what launchers that are no longer running left in ``work``:
    a sandbox's directory holds the environment its process was started with,
    and a launcher that was killed could not remove its own. A directory is
    left when its launcher still holds its lock — whatever process ids mean
    where that launcher runs — and when it is too young to have one yet."""
    try:
        entries = list(work.iterdir())
    except OSError:
        return
    for entry in entries:
        if not _BUNDLE_NAME.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            if (now if now is not None else time.time()) - entry.stat().st_mtime < _UNLOCKED_GRACE_S:
                continue
            descriptor = os.open(entry / _BUNDLE_LOCK, os.O_RDWR)
        except FileNotFoundError:
            shutil.rmtree(entry, ignore_errors=True)
            continue
        except OSError:
            continue
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            continue  # its launcher lives
        else:
            shutil.rmtree(entry, ignore_errors=True)
        finally:
            os.close(descriptor)


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def launch(argv: Sequence[str]) -> int:
    single, repeated, command = parse_command_line(argv)
    if RUNSC not in single or WORK not in single:
        raise LauncherError(f"{RUNSC} and {WORK} are required")
    network = single.get(NETWORK, NETWORK_SANDBOX)
    if network not in NETWORKS:
        raise LauncherError(f"{network!r} is not a network: one of {', '.join(NETWORKS)}")
    try:
        ports = sorted({int(port) for port in repeated[LOOPBACK_PORT]})
    except ValueError as exc:
        raise LauncherError(f"{LOOPBACK_PORT} takes a port number: {exc}") from exc
    if any(not 0 < port < 65536 for port in ports):
        raise LauncherError(f"{LOOPBACK_PORT} takes a port number between 1 and 65535")
    runsc = check_runsc(single[RUNSC])
    program = shutil.which(command[0])
    if program is None:
        raise FileNotFoundError(command[0])
    command = [program, *command[1:]]

    work = _private_dir(Path(single[WORK]))
    sweep(work)
    bundle = _private_dir(work / f"{os.getpid()}-{secrets.token_hex(4)}")
    lock = _held(bundle)
    try:
        return _launch_in(bundle, runsc, network, ports, single, repeated, command)
    finally:
        shutil.rmtree(bundle, ignore_errors=True)
        os.close(lock)


def _launch_in(
    bundle: Path,
    runsc: str,
    network: str,
    ports: list[int],
    single: dict[str, str],
    repeated: dict[str, list[str]],
    command: list[str],
) -> int:
    readable = list(repeated[READABLE])
    carried = network == NETWORK_SANDBOX and bool(ports)
    flags = [f"--root={_private_dir(bundle / 'state')}", "--ignore-cgroups", "--directfs=false", f"--network={network}"]
    if os.geteuid() != 0:
        flags.insert(0, "--rootless")
    if single.get(PLATFORM):
        flags.append(f"--platform={single[PLATFORM]}")
    extra: list[dict[str, object]] = []
    if network == NETWORK_SANDBOX:
        # By its path, from whoever starts this: looked for here it would be
        # looked for from a directory the last sandbox may have written to.
        passt = single.get(PASST, "")
        if not (os.path.isabs(passt) and os.access(passt, os.X_OK)):
            raise LauncherError(
                f"{PASST_PROGRAM} is not installed: a sandbox's own network needs it (or choose the host's network)"
            )
        flags.append(f"--passt-binary={passt}")
        servers = resolvers(repeated[DNS])
        if not servers:
            raise LauncherError(
                "no name server the sandbox could reach: this machine's are on its loopback — name one"
            )
        resolver = bundle / "resolv.conf"
        resolver.write_text("".join(f"nameserver {server}\n" for server in servers), encoding="utf-8")
        extra.append(_bind(os.path.realpath(RESOLVER_CONFIG), str(resolver), writable=False))
    listener: socket.socket | None = None
    wrapper: list[str] = []
    if carried:
        # The forwarder is this file, run by this interpreter, inside.
        interpreter = os.path.realpath(sys.executable)
        readable += [sys.base_prefix, interpreter, __file__]
        socket_dir = _private_dir(bundle / "loopback")
        listener = bind_unix_listener(str(socket_dir))
        threading.Thread(target=serve_loopback, args=(listener, frozenset(ports)), daemon=True).start()
        # To connect to, not to write in: what a sandbox made there would
        # be left on this machine after it.
        extra.append(_bind(_LOOPBACK_DIR, str(socket_dir), writable=False))
        flags.append("--host-uds=open")
        wrapper = [
            interpreter, "-I", "-S", os.path.realpath(__file__), FORWARD,
            f"{_LOOPBACK_DIR}/{_LOOPBACK_SOCKET}", *(str(port) for port in ports), "--",
        ]
    mounts = plan_mounts(
        readable=readable,
        writable=repeated[WRITABLE],
        writable_files=repeated[WRITABLE_FILE],
        mkdir_only=repeated[MKDIR_ONLY],
    )
    # Where every sandbox's description lies — its process's environment in
    # it — is not for a sandbox to see, whatever the scope's paths take in.
    mounts, covers = hidden_from(mounts, os.path.realpath(bundle.parent))
    extra += covers
    rootfs = bundle / "rootfs"
    rootfs.mkdir(mode=0o700)
    for name, target in root_links().items():
        os.symlink(target, rootfs / name)
    links = path_links(os.environ.get("PATH", ""), mounts)
    for where, target in links.items():
        _link_in(rootfs, where, target)
    # The program by the name it was found under, where the sandbox has that
    # name — a program may act by it — and where it really is otherwise: a
    # link to it in a directory the sandbox was not given is not there.
    found, real = _through_root_link(os.path.normpath(command[0])), os.path.realpath(command[0])
    named_inside = found in links or (_mounted(mounts, found) and _mounted(mounts, real))
    command = [*wrapper, found if named_inside else real, *command[1:]]
    # A working directory the sandbox was not given is not there to start in.
    cwd = os.path.realpath(os.getcwd())
    config = sandbox_config(
        command=command,
        env=dict(os.environ),
        cwd=cwd if _mounted(mounts, cwd) else "/",
        rootfs=str(rootfs),
        mounts=[*mounts, *extra],
    )
    # The environment is in it: this user's alone, and gone with the sandbox.
    descriptor = os.open(bundle / "config.json", os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(config, handle)
    name = f"sandbox-{bundle.name}"

    def deliver(number: int) -> bool:
        """To the command, through runsc: a signal sent to ``runsc run``
        itself takes the sandbox down around a command that never hears it.
        False while there is no sandbox to tell — then runsc is told."""
        try:
            told = subprocess.run(
                [runsc, *flags, "kill", name, str(int(number))], capture_output=True, timeout=10, check=False,
                env=_OWN_ENV,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return told.returncode == 0

    try:
        return _run_to_the_end(
            [runsc, *flags, "run", "--bundle", str(bundle), name], env=_OWN_ENV, die_with_parent=True, deliver=deliver,
        )
    finally:
        if listener is not None:
            listener.close()
        # A sandbox that ended on its own left nothing; one whose runsc was
        # stopped left its record, and is told to go before that is removed.
        if any((bundle / "state").glob("*.state")):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [runsc, *flags, "delete", "--force", name], capture_output=True, timeout=20, check=False,
                    env=_OWN_ENV,
                )


def _refused(reason: str) -> None:
    print(f"{SAID_BY}{reason}", file=sys.stderr)
    sys.exit(REFUSED)


def main(argv: Sequence[str]) -> None:
    if argv and argv[0] == FORWARD:
        sys.exit(forward(argv[1:]))
    _stop_when_told()
    try:
        sys.exit(launch(argv))
    except _Stopped as stopped:
        sys.exit(128 + stopped.number)
    except LauncherError as exc:
        _refused(str(exc))
    except FileNotFoundError as exc:
        _refused(f"{exc.filename or exc} is not installed, or not on PATH")
    except OSError as exc:
        _refused(f"no sandbox could be prepared: {exc}")


if __name__ == "__main__":
    main(sys.argv[1:])
