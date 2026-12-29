# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a confined runtime process may touch beyond what the application said.

The application's scope names the agent's own paths — its profile, its files,
its conversation's memory. The process also needs the system, its program and
node, the files it is handed and the services it is pointed at; those are the
same whichever runtime it runs, and are added here. A driver adds what is its
runtime's alone (its account directory, say) on top.
"""

import shutil
from collections.abc import Iterable, Mapping
from pathlib import Path

from crucible.confinement import ProcessScope, loopback_port, url_port

# What every runtime process reads, wherever its agent's files are: the
# system, the device nodes, the process table (another process's private
# entries stay out of reach — the kernel refuses them outside the domain).
SYSTEM_READABLE = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/opt", "/proc", "/dev")
# The resolver's configuration: /etc/resolv.conf is often a link into /run
# (systemd-resolved, NetworkManager), and a program that reads it itself —
# a statically linked one does — finds no name server without its target.
RESOLVER_CONFIG = Path("/etc/resolv.conf")
# Device nodes a shell writes to: discarding output, a terminal, randomness.
DEVICE_WRITABLE = ("/dev/null", "/dev/zero", "/dev/full", "/dev/tty", "/dev/ptmx")


def install_roots(program: str) -> list[Path]:
    """Where the runtime and node live when that is outside the system paths —
    a developer's own install under their home, say. For the program: the
    package tree it resolves into, or its own directory when that is a package,
    or the file alone — a lone binary in ``~/.local/bin`` says nothing of what
    lies beside it. For node: its prefix."""
    roots: list[Path] = []
    found = shutil.which(program)
    if found:
        real = Path(found).resolve()
        package_root = next((p.parent for p in real.parents if p.name == "node_modules"), None)
        if package_root is not None:
            roots += [package_root, real.parent.parent]
        else:
            roots.append(real.parent if (real.parent / "package.json").is_file() else real)
    node = shutil.which("node")
    if node:
        real = Path(node).resolve()
        roots += [real.parent, real.parent.parent]
    return roots


def resolver_files(config: Path = RESOLVER_CONFIG) -> list[Path]:
    """The file /etc/resolv.conf resolves to, when that is outside /etc."""
    try:
        target = config.resolve(strict=True)
    except OSError:
        return []
    return [] if target == config or target.is_relative_to("/etc") else [target]


def runtime_scope(
    application: ProcessScope,
    *,
    program: str,
    readable: Iterable[Path] = (),
    writable: Iterable[Path] = (),
    mkdir_only: Iterable[Path] = (),
    granted: Mapping[str, str],
    env: Mapping[str, str],
    urls: Iterable[str] = (),
) -> ProcessScope:
    """The application's scope plus what the process needs to run: the system,
    its program and node, ``readable`` (what the driver hands it: the profile,
    skills, a manifest) and ``writable`` (its memory), and the files it is
    pointed at by a path in what it was ``granted`` — a manifest passed as a
    plain variable, a certificate bundle; without this it would fail to open
    them, quietly. Where the application restricts the network, the services
    the process is pointed at by a URL in its environment (``env``, what it is
    started with) are services it was meant to reach — the tool server, a
    browser, a broker, a proxy — and their ports are added, as are those of
    ``urls``: services the driver points it at some other way (a server named
    over its connection). Those of them on this machine's loopback are named
    apart as well (``loopback_ports``), restricted network or not: a mechanism
    that gives the process a network of its own has to carry them to it."""
    reads = [Path(p) for p in SYSTEM_READABLE]
    reads += resolver_files()
    reads += install_roots(program)
    reads += list(readable)
    reads += [Path(v) for v in granted.values() if v.startswith("/") and Path(v).is_file()]
    ports = list(application.tcp_ports)
    # Of this machine a process reaches what the application named for it —
    # its loopback ports, and the ports it may connect to anywhere — and the
    # loopback services it is pointed at; not a port that happens to be a
    # remote URL's.
    local = list(dict.fromkeys((*application.loopback_ports, *application.tcp_ports)))
    for value in (*env.values(), *urls):
        port = url_port(value)
        if ports and port is not None and port not in ports:
            ports.append(port)
        port = loopback_port(value)
        if port is not None and port not in local:
            local.append(port)
    return ProcessScope(
        readable=(*application.readable, *reads),
        writable=(*application.writable, *writable),
        writable_files=(*application.writable_files, *(Path(p) for p in DEVICE_WRITABLE)),
        mkdir_only=(*application.mkdir_only, *mkdir_only),
        tcp_ports=tuple(ports),
        loopback_ports=tuple(local),
        env=dict(application.env),
    )
