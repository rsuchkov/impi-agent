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

from crucible.confinement import ProcessScope, url_port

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
    a developer's own install under their home, say. The directory holding the
    package tree the program resolves into, and node's prefix."""
    roots: list[Path] = []
    for name in (program, "node"):
        found = shutil.which(name)
        if not found:
            continue
        real = Path(found).resolve()
        package_root = next((p.parent for p in real.parents if p.name == "node_modules"), real.parent)
        roots += [package_root, real.parent.parent]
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
    over its connection)."""
    reads = [Path(p) for p in SYSTEM_READABLE]
    reads += resolver_files()
    reads += install_roots(program)
    reads += list(readable)
    reads += [Path(v) for v in granted.values() if v.startswith("/") and Path(v).is_file()]
    ports = list(application.tcp_ports)
    if ports:
        for value in (*env.values(), *urls):
            port = url_port(value)
            if port is not None and port not in ports:
                ports.append(port)
    return ProcessScope(
        readable=(*application.readable, *reads),
        writable=(*application.writable, *writable),
        writable_files=(*application.writable_files, *(Path(p) for p in DEVICE_WRITABLE)),
        mkdir_only=(*application.mkdir_only, *mkdir_only),
        tcp_ports=tuple(ports),
        env=dict(application.env),
    )
