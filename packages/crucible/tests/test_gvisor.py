# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""crucible.confinement's gVisor mechanism: the command it builds, what a
sandbox is given to see, the way to this machine's loopback, the launcher
from start to cleanup with a stand-in for ``runsc`` — and, where ``runsc`` is
installed (or CRUCIBLE_TEST_RUNSC names one), a sandbox actually holding."""

import fcntl
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from crucible.confinement import (
    GVISOR_LAUNCHER_PATH,
    GVisor,
    Landlock,
    MechanismUnavailable,
    ProcessScope,
    check_mechanism,
    confined_command,
    gvisor_launcher,
    inside_gvisor,
    loopback_port,
)
from crucible.confinement.gvisor_launcher import LauncherError

RUNSC = os.environ.get("CRUCIBLE_TEST_RUNSC") or shutil.which("runsc") or ""
needs_runsc = pytest.mark.skipif(
    not RUNSC or (gvisor_launcher.runsc_release(RUNSC) or 0) < gvisor_launcher.MIN_RELEASE,
    reason="no runsc new enough here (CRUCIBLE_TEST_RUNSC names one)",
)
needs_passt = pytest.mark.skipif(shutil.which("passt") is None, reason="a sandbox's own network needs passt")
SYSTEM = tuple(Path(p) for p in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc"))


def _until(condition: Callable[[], bool], *, timeout: float = 30.0) -> bool:
    """Whether ``condition`` came true within ``timeout`` — asked again and
    again, not waited for a fixed time."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


# -- the command -----------------------------------------------------------------------


def test_the_command_is_prefixed_by_the_gvisor_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("crucible.confinement.shutil.which", {"passt": "/usr/bin/passt"}.get)
    mechanism = GVisor(work_dir=tmp_path / "work", program="/opt/runsc", platform="kvm", dns=("10.0.0.2",))
    scope = ProcessScope(
        readable=(Path("/usr"),), writable=(tmp_path,), mkdir_only=(tmp_path / "agent",),
        tcp_ports=(443, 3128), loopback_ports=(8420, 9000, 8420),
    )
    command = confined_command(scope, ["pi", "--mode", "rpc"], python="/py", mechanism=mechanism)
    assert command == [
        "/py", "-I", "-S", str(GVISOR_LAUNCHER_PATH),
        "--runsc", "/opt/runsc", "--work", str(tmp_path / "work"), "--platform", "kvm",
        # passt by its path, found here: the launcher runs where the process does.
        "--network", "sandbox", "--passt", "/usr/bin/passt", "--dns", "10.0.0.2",
        # Of this machine, the ports named on its loopback, each once — and not
        # the ports the process may connect to elsewhere.
        "--loopback-port", "8420", "--loopback-port", "9000",
        "--readable", "/usr", "--writable", str(tmp_path), "--mkdir-only", str(tmp_path / "agent"),
        "--", "pi", "--mode", "rpc",
    ]


def test_a_scope_without_tcp_gets_no_network_and_the_hosts_network_carries_no_port(tmp_path: Path) -> None:
    sandbox = GVisor(work_dir=tmp_path, program="/opt/runsc", dns=("10.0.0.2",))
    quiet = sandbox.launcher_command(ProcessScope(no_tcp=True, loopback_ports=(8420,)), ["monty"], python="/py")
    assert quiet[quiet.index("--network") + 1] == "none"
    assert not {"--loopback-port", "--passt", "--dns"} & set(quiet)

    host = GVisor(work_dir=tmp_path, program="/opt/runsc", network="host")
    open_ = host.launcher_command(ProcessScope(tcp_ports=(443,), loopback_ports=(8420,)), ["pi"], python="/py")
    assert open_[open_.index("--network") + 1] == "host"
    assert not {"--loopback-port", "--passt"} & set(open_)
    assert (sandbox.own_network, host.own_network) == (True, False)


def test_landlock_is_the_mechanism_nobody_named(tmp_path: Path) -> None:
    scope = ProcessScope(readable=(Path("/usr"),))
    assert confined_command(scope, ["pi"], python="/py") == Landlock().launcher_command(scope, ["pi"], python="/py")
    assert (Landlock.fails_closed, GVisor.fails_closed) == (False, True)
    assert (Landlock.root_inside, GVisor.root_inside) == (False, True)


def test_under_landlock_the_named_loopback_ports_are_among_the_ports_where_ports_restrict() -> None:
    """The same scope, the same reach of this machine whatever holds the process."""
    restricted = Landlock().launcher_command(ProcessScope(tcp_ports=(443,), loopback_ports=(7000, 443)), ["pi"], python="/py")
    assert restricted[restricted.index("--connect-tcp"):restricted.index("--")] == [
        "--connect-tcp", "443", "--connect-tcp", "7000",
    ]
    # Unrestricted stays so: a port alone would be a restriction.
    assert "--connect-tcp" not in Landlock().launcher_command(ProcessScope(loopback_ports=(7000,)), ["pi"], python="/py")


def test_a_mechanism_is_one_of_the_two_names() -> None:
    assert check_mechanism("gvisor") == "gvisor"
    with pytest.raises(ValueError, match="not a confinement mechanism: one of landlock, gvisor"):
        check_mechanism("bubblewrap")


def test_the_launcher_reads_its_options_and_the_command() -> None:
    single, repeated, command = gvisor_launcher.parse_command_line(
        ["--runsc", "runsc", "--readable", "/usr", "--readable", "/etc", "--loopback-port", "80", "--", "sh", "-c", "true"]
    )
    assert single == {"--runsc": "runsc"}
    assert repeated["--readable"] == ["/usr", "/etc"] and repeated["--loopback-port"] == ["80"]
    assert command == ["sh", "-c", "true"]
    for wrong, said in (
        (["--runsc", "runsc"], "no command"),
        (["--runsc", "runsc", "--"], "no command after"),
        (["--runsc", "--", "true"], "has no value"),
        (["--bogus", "x", "--", "true"], "unknown option"),
    ):
        with pytest.raises(LauncherError, match=said):
            gvisor_launcher.parse_command_line(wrong)


# -- what a URL says of this machine ---------------------------------------------------


def test_a_loopback_port_is_a_urls_port_on_this_machine() -> None:
    assert loopback_port("http://127.0.0.1:8420/tools") == 8420
    assert loopback_port("http://localhost:9222") == 9222
    assert loopback_port("https://[::1]/x") == 443
    assert loopback_port("https://api.example.com/v1") is None
    assert loopback_port("http://10.0.0.5:8420") is None
    # An address a sandbox's own loopback does not answer to is not carried.
    assert loopback_port("http://127.8.8.8") is None
    assert loopback_port("/a/path") is None


def test_this_process_knows_whether_it_is_inside_gvisor(tmp_path: Path) -> None:
    inside = tmp_path / "version"
    inside.write_text("Linux version 4.19.0-gvisor #1 SMP Sun Jan 10 15:06:54 PST 2016\n")
    outside = tmp_path / "other"
    outside.write_text("Linux version 6.17.7 (builder@host) (gcc 15) #1 SMP\n")
    assert inside_gvisor(inside) is True
    assert inside_gvisor(outside) is False
    assert inside_gvisor(tmp_path / "missing") is False


# -- what a sandbox is given to see ----------------------------------------------------


def _places(mounts: list[dict[str, object]]) -> list[tuple[str, str]]:
    """(destination, how) in the order the mounts are made."""
    return [
        (str(m["destination"]), "tmpfs" if m["type"] == "tmpfs" else str(m["options"][-1]))  # type: ignore[index]
        for m in mounts
    ]


def test_paths_are_mounted_outer_first_and_writing_wins(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for name in ("profile", "files/conv", "files/conv/sub", "shared", "a-dir"):
        (root / name).mkdir(parents=True)
    for name in ("note.txt", "log.txt"):
        (root / name).write_text("x")
    mounts = gvisor_launcher.plan_mounts(
        readable=[
            str(root / "files"), str(root / "profile"), str(root / "files/conv/sub"), str(root / "note.txt"),
            str(root / "a-dir"),
        ],
        # A writable path that is a file is that file, as under Landlock.
        writable=[str(root / "files/conv"), str(root / "shared"), str(root / "missing"), str(root / "log.txt")],
        # A directory is not a file to rewrite: it keeps what else names it.
        writable_files=[str(root / "note.txt"), str(root / "absent.txt"), str(root / "a-dir")],
    )
    assert _places(mounts) == [
        (str(root / "a-dir"), "ro"),
        (str(root / "files"), "ro"),
        (str(root / "log.txt"), "rw"),
        # Read and written: written.
        (str(root / "note.txt"), "rw"),
        (str(root / "profile"), "ro"),
        (str(root / "shared"), "rw"),
        # Beneath the read-only directory, and made after it.
        (str(root / "files/conv"), "rw"),
        # files/conv/sub is beneath a writable directory: not narrowed to reading.
    ]


def test_what_the_sandbox_serves_itself_is_never_mounted_over() -> None:
    mounts = gvisor_launcher.plan_mounts(
        readable=["/proc", "/dev", "/usr"], writable_files=["/dev/null", "/dev/tty"], writable=["/sys"],
    )
    assert _places(mounts) == [("/usr", "ro")]


def test_a_mkdir_only_directory_is_the_sandboxes_own_with_the_hosts_files_read_only(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    agent = root / "agent"
    (agent / "sessions").mkdir(parents=True)
    (agent / "extensions").mkdir()
    (agent / "extensions/one.ts").write_text("x")
    (agent / "auth.json").write_text("{}")
    (agent / "settings.json").write_text("{}")
    mounts = gvisor_launcher.plan_mounts(
        readable=[str(agent)], mkdir_only=[str(agent)], writable=[str(agent / "sessions")],
    )
    assert _places(mounts) == [
        (str(agent), "tmpfs"),
        (str(agent / "auth.json"), "ro"),
        (str(agent / "extensions"), "ro"),
        (str(agent / "sessions"), "rw"),
        (str(agent / "settings.json"), "ro"),
    ]
    # Not readable: only the room to make directories, nothing of the host's.
    assert _places(gvisor_launcher.plan_mounts(mkdir_only=[str(agent)])) == [(str(agent), "tmpfs")]


def test_a_lock_held_this_instant_and_a_link_out_of_the_scope_are_not_mounted(tmp_path: Path) -> None:
    """A lock directory mounted read-only would be one nobody inside could
    release; a link mounted would be its target, which the scope never named."""
    root = tmp_path.resolve()
    agent, outside, library = root / "agent", root / "outside", root / "library"
    for directory in (agent / "auth.json.lock", outside, library):
        directory.mkdir(parents=True)
    (agent / "auth.json").write_text("{}")
    (outside / "secret.txt").write_text("another agent's")
    (library / "skill.md").write_text("x")
    shared = root / "shared"
    (shared / "notes").mkdir(parents=True)
    (shared / "notes" / "n.md").write_text("x")
    (agent / "elsewhere").symlink_to(outside)
    (agent / "skills").symlink_to(library)
    (agent / "dangling").symlink_to(root / "nowhere")
    # Into what some sandbox writes: its writer could swap the target for a
    # link of their own between this plan and the mount.
    (agent / "notes").symlink_to(shared / "notes")
    mounts = gvisor_launcher.plan_mounts(
        readable=[str(agent), str(library), str(shared)], writable=[str(shared)], mkdir_only=[str(agent)],
    )
    assert [(str(m["destination"]), str(m.get("source"))) for m in mounts] == [
        (str(agent), "tmpfs"),
        (str(library), str(library)),
        (str(shared), str(shared)),
        (str(agent / "auth.json"), str(agent / "auth.json")),
        # A link into what the scope names is that, mounted by where it really is.
        (str(agent / "skills"), str(library)),
    ]


def test_where_the_sandboxes_are_described_is_hidden_under_every_name_it_would_be_seen_by(tmp_path: Path) -> None:
    """Each sandbox's description holds its process's environment."""
    root = tmp_path.resolve()
    data, agent = root / "data", root / "agent"
    kept = data / "sandboxes"
    (kept / "123-abcd1234").mkdir(parents=True)
    (data / "files").mkdir()
    agent.mkdir()
    (root / "alias").symlink_to(data)
    (agent / "peek").symlink_to(kept)
    (agent / "inside").symlink_to(kept / "123-abcd1234")
    planned = gvisor_launcher.plan_mounts(
        readable=[str(root / "alias"), str(agent), str(kept / "123-abcd1234")], mkdir_only=[str(agent)],
    )
    mounts, covers = gvisor_launcher.hidden_from(planned, str(kept))
    # What comes from inside it is not mounted at all, by whatever name …
    assert sorted(str(m["destination"]) for m in mounts) == sorted(
        [str(data), str(root / "alias"), str(agent), str(agent / "peek")]
    )
    # … and it is empty wherever a mount of something above it would show it.
    assert sorted(str(m["destination"]) for m in covers) == sorted(
        [str(kept), str(root / "alias" / "sandboxes"), str(agent / "peek")]
    )
    assert {m["type"] for m in covers} == {"tmpfs"}
    # A scope that takes in nothing of it changes nothing.
    plain = gvisor_launcher.plan_mounts(readable=[str(data / "files")])
    assert gvisor_launcher.hidden_from(plain, str(kept)) == (plain, [])


def test_a_path_named_through_a_link_is_there_under_both_names(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "real").mkdir()
    (root / "link").symlink_to("real")
    mounts = gvisor_launcher.plan_mounts(readable=[str(root / "link")])
    assert sorted((str(m["destination"]), str(m["source"])) for m in mounts) == [
        (str(root / "link"), str(root / "real")),
        (str(root / "real"), str(root / "real")),
    ]


def test_a_command_linked_into_what_the_sandbox_is_given_keeps_its_name(tmp_path: Path) -> None:
    """A version manager's directory of links, on PATH and not in the scope:
    the names that lead into the scope are made in the sandbox, the others not."""
    root = tmp_path.resolve()
    install, other, shims, plain = root / "install/bin", root / "other", root / "shims", root / "plain"
    for directory in (install, other, shims, plain):
        directory.mkdir(parents=True)
    for program in (install / "node", other / "secret-tool", plain / "tool"):
        program.write_text("#!/bin/sh\n")
    (shims / "node").symlink_to(install / "node")
    (shims / "secret-tool").symlink_to(other / "secret-tool")
    (shims / "gone").symlink_to(root / "nowhere")
    (root / "current").symlink_to(install.parent)  # a directory reached through a link
    mounts = gvisor_launcher.plan_mounts(readable=[str(install.parent)])
    search = os.pathsep.join([str(shims), str(root / "current/bin"), str(plain), str(install), "relative", str(root / "absent")])
    assert gvisor_launcher.path_links(search, mounts) == {
        str(shims / "node"): str(install / "node"),
        str(root / "current/bin/node"): str(install / "node"),
    }
    rootfs = root / "rootfs"
    rootfs.mkdir()
    gvisor_launcher._link_in(rootfs, str(shims / "node"), str(install / "node"))
    made = rootfs / str(shims / "node").lstrip("/")
    assert made.is_symlink() and os.readlink(made) == str(install / "node")
    # Never through a link out of the root it is making, at any depth: not a
    # link, and not a directory on the way to one.
    (rootfs / "out").symlink_to(other)
    gvisor_launcher._link_in(rootfs, "/out/planted", "/x")
    gvisor_launcher._link_in(rootfs, "/out/deep/planted", "/x")
    assert sorted(p.name for p in other.iterdir()) == ["secret-tool"]


def test_the_sandboxes_process_is_a_root_with_no_power_in_a_read_only_root(tmp_path: Path) -> None:
    config = gvisor_launcher.sandbox_config(
        command=["/usr/bin/node", "cli.js"], env={"HOME": "/h", "TOKEN": "t"}, cwd="/h",
        rootfs=str(tmp_path), mounts=[{"destination": "/usr", "type": "bind", "source": "/usr", "options": ["rbind", "ro"]}],
    )
    process = config["process"]
    assert isinstance(process, dict)
    assert process["args"] == ["/usr/bin/node", "cli.js"] and process["cwd"] == "/h"
    assert process["env"] == ["HOME=/h", "TOKEN=t"]
    assert process["user"] == {"uid": 0, "gid": 0} and process["noNewPrivileges"] is True
    assert all(held == [] for held in process["capabilities"].values())
    assert config["root"] == {"path": str(tmp_path), "readonly": True}
    destinations = [m["destination"] for m in config["mounts"]]  # type: ignore[union-attr]
    assert destinations == ["/proc", "/dev", "/dev/shm", "/tmp", "/usr"]
    # No network namespace of the caller's making: runsc's --network decides.
    assert {"type": "network"} not in config["linux"]["namespaces"]  # type: ignore[index]

    named = gvisor_launcher.sandbox_config(
        command=["true"], env={}, cwd="/", rootfs=str(tmp_path),
        mounts=[{"destination": "/tmp", "type": "bind", "source": "/tmp", "options": ["rbind", "rw"]}],
    )
    assert [m["destination"] for m in named["mounts"]].count("/tmp") == 1  # type: ignore[union-attr]


def test_a_sandbox_is_told_resolvers_it_can_reach(tmp_path: Path) -> None:
    stub = tmp_path / "resolv.conf"
    stub.write_text("# stub\nnameserver 127.0.0.53\noptions edns0\n")
    upstream = tmp_path / "upstream.conf"
    upstream.write_text("nameserver 192.168.1.1\nnameserver fe80::1%eth0\nnameserver 192.168.1.1\nnameserver 1.1.1.1\n")
    files = [str(stub), str(upstream)]
    # The stub is on the loopback: the real ones beside it, IPv4, each once.
    assert gvisor_launcher.resolvers([], files=files) == ["192.168.1.1", "1.1.1.1"]
    assert gvisor_launcher.resolvers(["9.9.9.9"], files=files) == ["9.9.9.9"]
    assert gvisor_launcher.resolvers([], files=[str(stub), str(tmp_path / "missing")]) == []


# -- runsc itself ------------------------------------------------------------------------


def _fake_runsc(directory: Path, said: str) -> str:
    path = directory / "runsc"
    path.write_text(f"#!/bin/sh\necho '{said}'\n")
    path.chmod(0o755)
    return str(path)


def test_a_runsc_that_is_missing_or_too_old_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(LauncherError, match="is not installed"):
        gvisor_launcher.check_runsc(str(tmp_path / "absent"))
    # Never looked for from where the launcher runs — a directory an earlier
    # sandbox may have written a `runsc` of its own into.
    planted = tmp_path / "cwd" / "vendor"
    planted.mkdir(parents=True)
    _fake_runsc(planted, "runsc version release-20261228.0")
    monkeypatch.chdir(tmp_path / "cwd")
    monkeypatch.setenv("PATH", f"{planted}{os.pathsep}{os.environ['PATH']}")
    for unfound in ("vendor/runsc", "runsc", "./vendor/runsc"):
        with pytest.raises(LauncherError, match="is not installed"):
            gvisor_launcher.check_runsc(unfound)
    # The engine names it by where it found it, from its own directory.
    named = GVisor(work_dir=tmp_path / "work", program="vendor/runsc", network="host").launcher_command(
        ProcessScope(), ["true"], python="/py"
    )
    assert named[named.index("--runsc") + 1] == str(planted / "runsc")
    with pytest.raises(LauncherError, match="does not say which gVisor release"):
        gvisor_launcher.check_runsc(_fake_runsc(tmp_path, "something else"))
    with pytest.raises(LauncherError, match="older than 20261130"):
        gvisor_launcher.check_runsc(_fake_runsc(tmp_path, "runsc version release-20261109.0"))
    new = _fake_runsc(tmp_path, "runsc version release-20261228.0")
    assert gvisor_launcher.check_runsc(new) == new
    assert gvisor_launcher.runsc_release(new) == 20261228


def test_nothing_runs_when_no_sandbox_can(tmp_path: Path) -> None:
    """A process the mechanism cannot hold is not started at all, and stderr
    says why — with the launcher's own status, not one a command could give."""
    marker = tmp_path / "ran"
    mechanism = GVisor(work_dir=tmp_path / "work", program=str(tmp_path / "absent"))
    done = subprocess.run(
        mechanism.launcher_command(ProcessScope(readable=SYSTEM, writable=(tmp_path,)), ["touch", str(marker)]),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert done.returncode == gvisor_launcher.REFUSED == 126
    assert done.stderr.startswith("confinement: ") and "is not installed" in done.stderr
    assert not marker.exists()
    with pytest.raises(MechanismUnavailable, match="is not installed"):
        mechanism.check_available()


# -- the launcher, with a stand-in for runsc ---------------------------------------------

# Answers --version like a release new enough, and for `run` notes the
# sandbox's description and becomes the command on this machine — so the
# launcher's own work (what it describes, passes on, returns and removes) is
# tested where there is no gVisor.
_STAND_IN = """#!{python}
import json, os, shutil, sys
args = sys.argv[1:]
if "--version" in args:
    print("runsc version release-20261228.0")
    sys.exit(0)
if "kill" in args:
    sys.exit(1)  # no sandbox of this one's to tell: the launcher tells the stand-in itself
if "run" not in args:
    sys.exit(0)
bundle = args[args.index("--bundle") + 1]
config = json.load(open(os.path.join(bundle, "config.json")))
shutil.copy(os.path.join(bundle, "config.json"), {noted!r})
json.dump(
    {{"flags": args, "lock": os.path.exists(os.path.join(bundle, "lock")), "environment": dict(os.environ)}},
    open({noted!r} + ".flags", "w"),
)
os.chdir(config["process"]["cwd"])
# As runsc does: the command's environment is the description's, not this program's.
os.execve(config["process"]["args"][0], config["process"]["args"], dict(e.split("=", 1) for e in config["process"]["env"]))
"""


@pytest.fixture
def stand_in(tmp_path: Path) -> tuple[GVisor, Path]:
    """The mechanism over a stand-in ``runsc``, and where that notes the
    sandbox it was asked for."""
    noted = tmp_path / "noted.json"
    program = tmp_path / "stand-in" / "runsc"
    program.parent.mkdir()
    program.write_text(_STAND_IN.format(python=sys.executable, noted=str(noted)))
    program.chmod(0o755)
    return GVisor(work_dir=tmp_path / "work", program=str(program), network="host"), noted


def test_the_launcher_describes_the_sandbox_runs_it_and_removes_what_it_made(
    tmp_path: Path, stand_in: tuple[GVisor, Path],
) -> None:
    mechanism, noted = stand_in
    given, other = tmp_path / "given", tmp_path / "other"
    given.mkdir()
    other.mkdir()
    scope = ProcessScope(readable=SYSTEM, writable=(given,))
    done = subprocess.run(
        mechanism.launcher_command(scope, ["sh", "-c", "read line; echo \"$line / $GIVEN\"; exit 7"]),
        input="from the parent\n", capture_output=True, text=True, timeout=30, check=False,
        cwd=given, env={**os.environ, "GIVEN": "kept"},
    )
    assert (done.returncode, done.stdout) == (7, "from the parent / kept\n"), done.stderr
    config = json.loads(noted.read_text())
    assert config["process"]["cwd"] == str(given.resolve())
    assert "GIVEN=kept" in config["process"]["env"]
    assert config["process"]["args"][0] == shutil.which("sh")  # by the name it was found under, which is mounted
    flags = json.loads(Path(f"{noted}.flags").read_text())
    assert "--network=host" in flags["flags"] and "--rootless" in flags["flags"] and flags["lock"]
    # runsc itself is not run with the command's environment — its HOME and
    # TMPDIR are directories a sandbox writes.
    assert not {"GIVEN", "HOME", "TMPDIR"} & set(flags["environment"])
    # A working directory the sandbox was not given is not there to start in.
    again = subprocess.run(
        mechanism.launcher_command(scope, ["true"]), capture_output=True, text=True, timeout=30, check=False, cwd=other,
    )
    assert again.returncode == 0, again.stderr
    assert json.loads(noted.read_text())["process"]["cwd"] == "/"
    # The sandbox's directory — its process's environment in it — is gone.
    assert list((tmp_path / "work").iterdir()) == []


def test_a_scope_that_takes_in_the_sandboxes_own_directory_does_not_show_it(
    tmp_path: Path, stand_in: tuple[GVisor, Path],
) -> None:
    """Every sandbox's description lies there, a process's environment in it."""
    mechanism, noted = stand_in
    done = subprocess.run(
        mechanism.launcher_command(ProcessScope(readable=(*SYSTEM, tmp_path)), ["true"]),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert done.returncode == 0, done.stderr
    mounts = json.loads(noted.read_text())["mounts"]
    assert mounts[-1] == {"destination": str((tmp_path / "work").resolve()), "type": "tmpfs", "source": "tmpfs"}


def test_a_signal_sent_to_the_launcher_reaches_the_command(tmp_path: Path, stand_in: tuple[GVisor, Path]) -> None:
    mechanism, _noted = stand_in
    running = subprocess.Popen(
        mechanism.launcher_command(
            ProcessScope(readable=SYSTEM), ["sh", "-c", "trap 'exit 42' TERM; echo up; while :; do sleep 0.05; done"],
        ),
        stdout=subprocess.PIPE,
    )
    assert running.stdout is not None and running.stdout.readline() == b"up\n"
    running.send_signal(signal.SIGTERM)
    assert running.wait(timeout=20) == 42
    assert list((tmp_path / "work").iterdir()) == []


def test_what_cannot_be_prepared_is_said_as_a_refusal(tmp_path: Path, stand_in: tuple[GVisor, Path]) -> None:
    mechanism, _noted = stand_in
    base = mechanism.launcher_command(ProcessScope(readable=SYSTEM), ["true"])
    cut = base.index("--readable")

    def refused(options: list[str], command: list[str] | None = None) -> str:
        argv = [*base[:cut], *options, *base[cut:]] if command is None else [*base[: base.index("--") + 1], *command]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
        assert done.returncode == 126, (done.returncode, done.stderr)
        assert done.stderr.startswith("confinement: ") and "Traceback" not in done.stderr
        return done.stderr

    assert "is not a network" in refused(["--network", "bridge"])
    assert "takes a port number" in refused(["--loopback-port", "http"])
    assert "between 1 and 65535" in refused(["--loopback-port", "0"])
    # A sandbox's own network without passt named by its path.
    assert "passt is not installed" in refused(["--network", "sandbox"])
    assert "passt is not installed" in refused(["--network", "sandbox", "--passt", "passt"])
    assert "no-such-program is not installed, or not on PATH" in refused([], ["no-such-program"])
    # A work directory that cannot be made.
    (tmp_path / "blocked").write_text("a file")
    blocked = [str(tmp_path / "blocked" / "work") if part == str(tmp_path / "work") else part for part in base]
    done = subprocess.run(blocked, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 126 and done.stderr.startswith("confinement: no sandbox could be prepared")


def test_what_dead_launchers_left_is_swept_and_a_living_ones_is_not(tmp_path: Path) -> None:
    old = time.time() - 3600

    def left(name: str, *, locked: bool = True, aged: bool = True) -> Path:
        directory = tmp_path / name
        directory.mkdir()
        (directory / "config.json").write_text('{"env": ["TOKEN=t"]}')
        if locked:
            (directory / "lock").touch()
        if aged:
            os.utime(directory, (old, old))
        return directory

    dead = left("1234-abcd1234")
    never_locked = left("1235-abcd1234", locked=False)
    living = left("1236-abcd1234")
    young = left("1237-abcd1234", aged=False)
    other = left("worker")
    not_ours = left("1238-notahexid")
    # Whatever process ids mean where its launcher runs: the lock says it lives.
    held = os.open(living / "lock", os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        gvisor_launcher.sweep(tmp_path)
    finally:
        os.close(held)
    assert not dead.exists() and not never_locked.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([living.name, young.name, other.name, not_ours.name])


# -- the way to this machine's loopback --------------------------------------------------


def _echo(address: str, port: int = 0) -> socket.socket:
    """A server at ``address`` that answers what it is sent, upper-cased."""
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((address, port))
    server.listen(8)

    def serve() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            with connection:
                while data := connection.recv(4096):
                    connection.sendall(data.upper())

    threading.Thread(target=serve, daemon=True).start()
    return server


@pytest.fixture
def echo_port() -> Iterator[int]:
    """Such a server on this machine's loopback."""
    server = _echo("127.0.0.1")
    yield server.getsockname()[1]
    server.close()


def _asked(path: Path, port: int, said: bytes) -> bytes:
    """What comes back over the unix socket for ``said``, to ``port``."""
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(10)
    with client:
        client.connect(str(path))
        client.sendall(struct.pack("!H", port) + said)
        client.shutdown(socket.SHUT_WR)
        heard = b""
        try:
            while chunk := client.recv(4096):
                heard += chunk
        except ConnectionResetError:
            pass  # closed with what was sent still unread: nothing came back
        return heard


def test_a_named_port_of_this_machine_is_reached_over_the_socket_and_no_other(tmp_path: Path, echo_port: int) -> None:
    # Deeper than a socket's address may be long: bound all the same.
    deep = tmp_path / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    listener = gvisor_launcher.bind_unix_listener(str(deep))
    assert (deep / "socket").stat().st_mode & 0o777 == 0o600
    threading.Thread(
        target=gvisor_launcher.serve_loopback, args=(listener, frozenset({echo_port})), daemon=True
    ).start()
    try:
        # The address a client uses is short: the sandbox mounts the directory.
        short = tmp_path / "s"
        short.symlink_to(deep)
        assert _asked(short / "socket", echo_port, b"hello") == b"HELLO"
        # A port nobody named: closed, unanswered.
        assert _asked(short / "socket", echo_port + 1 if echo_port < 65535 else 1, b"hello") == b""
        # And the way in is still open after a refusal.
        assert _asked(short / "socket", echo_port, b"again") == b"AGAIN"
    finally:
        listener.close()


def test_the_forwarder_carries_a_port_of_its_own_loopback_out_and_returns_the_commands_status(tmp_path: Path) -> None:
    """Both halves on this machine: the half that runs inside a sandbox
    listens on 127.0.0.1, the half outside is pointed at a stand-in for "this
    machine's loopback" at another loopback address."""
    outside = _echo("127.0.0.2")
    port = outside.getsockname()[1]
    listener = gvisor_launcher.bind_unix_listener(str(tmp_path))
    threading.Thread(
        target=gvisor_launcher.serve_loopback, args=(listener, frozenset({port})),
        kwargs={"hosts": ("127.0.0.2",)}, daemon=True,
    ).start()
    client = (
        "import socket, sys\n"
        f"s = socket.create_connection(('127.0.0.1', {port}), timeout=10)\n"
        "s.sendall(b'ping'); s.shutdown(socket.SHUT_WR)\n"
        "print(s.recv(64).decode()); sys.exit(7)\n"
    )
    try:
        done = subprocess.run(
            [
                sys.executable, "-I", "-S", str(GVISOR_LAUNCHER_PATH), "--forward", str(tmp_path / "socket"), str(port),
                "--", sys.executable, "-I", "-S", "-c", client,
            ],
            capture_output=True, text=True, timeout=30, check=False,
        )
    finally:
        listener.close()
        outside.close()
    assert (done.returncode, done.stdout.strip()) == (7, "PING"), done.stderr


# -- a sandbox actually holding ------------------------------------------------------------


@pytest.fixture
def elsewhere() -> Iterator[Path]:
    """A directory that is not under /tmp — where pytest's own are: a
    sandbox's /tmp is its own, and lies over what its root holds there."""
    try:
        made = tempfile.mkdtemp(prefix="crucible-test-", dir="/var/tmp")
    except OSError:
        pytest.skip("/var/tmp cannot be written to")
    try:
        yield Path(made).resolve()
    finally:
        shutil.rmtree(made, ignore_errors=True)


def _sandboxed(
    mechanism: GVisor,
    scope: ProcessScope,
    script: str,
    *,
    said: str | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        mechanism.launcher_command(scope, ["sh", "-c", script]),
        capture_output=True, text=True, timeout=120, check=False, input=said, cwd=cwd, env=env,
    )


@needs_runsc
@pytest.mark.timeout(180)
def test_a_sandboxed_process_sees_only_what_it_was_given(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    mine, other, profile, account = root / "conv-a", root / "conv-b", root / "profile", root / "account"
    for directory in (mine, other, profile, account):
        directory.mkdir()
    (other / "memory.txt").write_text("someone else's")
    (profile / "SYSTEM.md").write_text("prompt")
    (account / "auth.json").write_text("credential")
    (account / "elsewhere").symlink_to(other)
    neighbour = subprocess.Popen(["sleep", "120"], env={"PROOF": "neighbours"})
    try:
        done = _sandboxed(
            GVisor(work_dir=root / "work", program=RUNSC, network="host"),
            ProcessScope(readable=(*SYSTEM, profile, account), writable=(mine,), mkdir_only=(account,), no_tcp=True),
            f"""
            read line; echo "stdin=$line"
            echo "kernel=$(uname -r) uid=$(id -u) cwd=$(pwd) var=$GIVEN"
            echo mine > {mine}/note.txt && echo own-write=ok
            cat {profile}/SYSTEM.md
            echo x > {profile}/planted 2>/dev/null || echo profile-write=refused
            cat {other}/memory.txt 2>/dev/null || echo other-conversation=absent
            cat /proc/{neighbour.pid}/environ 2>/dev/null || echo neighbour-environ=absent
            kill -9 {neighbour.pid} 2>/dev/null || echo neighbour-signal=refused
            cat {account}/auth.json; echo
            mkdir {account}/auth.json.lock && rmdir {account}/auth.json.lock && echo lock=made-and-released
            echo x > {account}/auth.json 2>/dev/null || echo credential-write=refused
            cat {account}/elsewhere/memory.txt 2>/dev/null || echo link-out-of-scope=absent
            echo said-on-stderr >&2
            exit 7
            """,
            said="from the parent\n", cwd=str(mine), env={**os.environ, "GIVEN": "kept"},
        )
        assert done.returncode == 7, done.stderr
        said = done.stdout
        assert "stdin=from the parent" in said
        assert f"-gvisor uid=0 cwd={mine} var=kept" in said
        assert "own-write=ok" in said and "prompt" in said and "credential\n" in said
        for held in (
            "profile-write=refused", "other-conversation=absent", "neighbour-environ=absent", "neighbour-signal=refused",
            "lock=made-and-released", "credential-write=refused", "link-out-of-scope=absent",
        ):
            assert held in said, said
        assert "said-on-stderr" in done.stderr
        # Written inside as the sandbox's root; on this machine, as this user.
        assert (mine / "note.txt").stat().st_uid == os.getuid()
        assert not (profile / "planted").exists()
        assert (account / "auth.json").read_text() == "credential" and not (account / "auth.json.lock").exists()
        assert neighbour.poll() is None
        # Nothing of the sandbox is left once it has ended.
        assert not any((root / "work").iterdir())
    finally:
        neighbour.kill()
        neighbour.wait()


def _this_machines_addresses() -> tuple[str, str]:
    """This machine's own address towards the world and its default gateway's
    ('' for one that cannot be told)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        own = probe.getsockname()[0]
    except OSError:
        own = ""
    finally:
        probe.close()
    gateway = ""
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            fields = line.split()
            if fields[1] == "00000000":
                gateway = socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
                break
    except (OSError, IndexError, ValueError):
        pass
    return own, gateway


@needs_runsc
@needs_passt
@pytest.mark.timeout(180)
def test_of_this_machine_a_sandbox_reaches_the_named_loopback_port_alone(tmp_path: Path, echo_port: int) -> None:
    """Not another loopback port, and not this machine by its own address or
    its gateway's — which is how a sandbox's network would otherwise name it."""
    unnamed = _echo("127.0.0.1")
    everywhere = _echo("0.0.0.0")
    own, gateway = _this_machines_addresses()
    targets = [
        ("named", "127.0.0.1", echo_port), ("unnamed", "127.0.0.1", unnamed.getsockname()[1]),
        *([("own-address", own, everywhere.getsockname()[1])] if own else []),
        *([("gateway-named", gateway, echo_port), ("gateway-any", gateway, everywhere.getsockname()[1])] if gateway else []),
    ]
    probe = (
        "import socket\n"
        "def ask(host, port):\n"
        "    try:\n"
        "        with socket.create_connection((host, port), timeout=4) as s:\n"
        "            s.sendall(b'ping'); s.shutdown(socket.SHUT_WR); return s.recv(64).decode() or 'closed'\n"
        "    except OSError:\n"
        "        return 'no'\n"
        f"for label, host, port in {targets!r}:\n"
        "    print(label + '=' + ask(host, port))\n"
    )
    try:
        mechanism = GVisor(work_dir=tmp_path.resolve() / "work", program=RUNSC, dns=("192.0.2.1",))
        python = Path(sys.executable).resolve()
        done = subprocess.run(
            mechanism.launcher_command(
                ProcessScope(readable=(*SYSTEM, Path(sys.base_prefix).resolve()), loopback_ports=(echo_port,)),
                [str(python), "-I", "-S", "-c", probe],
            ),
            capture_output=True, text=True, timeout=120, check=False,
        )
        assert done.returncode == 0, done.stderr
        heard = dict(line.split("=", 1) for line in done.stdout.split())
        assert heard.pop("named") == "PING"
        assert set(heard.values()) == {"no"}, heard
    finally:
        unnamed.close()
        everywhere.close()


@needs_runsc
@pytest.mark.timeout(180)
def test_a_script_finds_its_interpreter_by_a_name_linked_from_outside_the_scope(elsewhere: Path) -> None:
    root = elsewhere
    install, shims = root / "install/bin", root / "shims"
    install.mkdir(parents=True)
    shims.mkdir()
    interpreter = install / "mynode"
    interpreter.write_text('#!/bin/sh\necho "ran $(basename "$1") by $0"\n')
    interpreter.chmod(0o755)
    (shims / "mynode").symlink_to(interpreter)
    script = install / "tool"
    script.write_text("#!/usr/bin/env mynode\n")
    script.chmod(0o755)
    (shims / "tool").symlink_to(script)
    done = subprocess.run(
        GVisor(work_dir=root / "work", program=RUNSC, network="host").launcher_command(
            ProcessScope(readable=(*SYSTEM, install.parent), no_tcp=True), ["tool"],
        ),
        capture_output=True, text=True, timeout=120, check=False,
        env={**os.environ, "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}"},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == f"ran tool by {shims / 'mynode'}"


@needs_runsc
@pytest.mark.timeout(180)
def test_a_stopped_launcher_ends_its_sandbox_and_a_killed_ones_is_cleaned_up_by_the_next(tmp_path: Path) -> None:
    work = tmp_path.resolve() / "work"
    mechanism = GVisor(work_dir=work, program=RUNSC, network="host")
    scope = ProcessScope(readable=SYSTEM, no_tcp=True)

    def started() -> tuple[subprocess.Popen[bytes], Path]:
        before = set(work.iterdir()) if work.exists() else set()
        running = subprocess.Popen(
            mechanism.launcher_command(scope, ["sh", "-c", "echo up; sleep 300"]), stdout=subprocess.PIPE
        )
        assert running.stdout is not None and running.stdout.readline() == b"up\n"
        (bundle,) = set(work.iterdir()) - before
        return running, bundle

    def alive(bundle: Path) -> bool:
        marker = str(bundle).encode()
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    if marker in (entry / "cmdline").read_bytes():
                        return True
                except OSError:
                    continue
        return False

    # Asked to stop: the sandbox ends in good time — its first process is the
    # command itself here — and nothing of it is left.
    running, bundle = started()
    asked = time.monotonic()
    running.send_signal(signal.SIGTERM)
    running.wait(timeout=30)
    assert time.monotonic() - asked < 4
    assert _until(lambda: not alive(bundle)) and not bundle.exists()

    # Killed: runsc is told to die with its launcher, and the sandbox goes
    # with runsc; what the launcher could not remove waits for the next one.
    running, bundle = started()
    running.send_signal(signal.SIGKILL)
    running.wait()
    assert _until(lambda: not alive(bundle))
    assert bundle.exists()
    # Too young to be told from one whose launcher has not locked it yet.
    assert _sandboxed(mechanism, scope, "true").returncode == 0 and bundle.exists()
    long_ago = time.time() - 3600
    os.utime(bundle, (long_ago, long_ago))
    assert _sandboxed(mechanism, scope, "true").returncode == 0
    assert not bundle.exists()


@needs_runsc
@pytest.mark.timeout(180)
@pytest.mark.parametrize("carried", [False, True], ids=["the command first", "behind the forwarder"])
def test_a_signal_reaches_the_command_in_a_real_sandbox_and_its_answer_is_the_status(
    tmp_path: Path, echo_port: int, carried: bool,
) -> None:
    """Sent to runsc itself a signal takes the sandbox down around a command
    that never hears it: the command is told through runsc."""
    if carried and shutil.which("passt") is None:
        pytest.skip("a sandbox's own network needs passt")
    mechanism = GVisor(
        work_dir=tmp_path.resolve() / "work", program=RUNSC, network="sandbox" if carried else "host", dns=("192.0.2.1",),
    )
    scope = ProcessScope(
        readable=(*SYSTEM, Path(sys.base_prefix).resolve()), loopback_ports=(echo_port,) if carried else (),
    )
    for script, status in (
        ("trap 'exit 42' TERM; echo up; while :; do sleep 0.05; done", 42),
        ("echo up; exec sleep 300", 128 + signal.SIGTERM),  # nothing of its own to say: ended by the signal
    ):
        running = subprocess.Popen(mechanism.launcher_command(scope, ["sh", "-c", script]), stdout=subprocess.PIPE)
        assert running.stdout is not None and running.stdout.readline() == b"up\n"
        running.send_signal(signal.SIGTERM)
        assert running.wait(timeout=30) == status
    assert not any((tmp_path.resolve() / "work").iterdir())


@needs_runsc
@needs_passt
@pytest.mark.timeout(180)
def test_a_sandbox_cannot_leave_anything_where_the_way_to_this_machine_is(tmp_path: Path, echo_port: int) -> None:
    work = tmp_path.resolve() / "work"
    mechanism = GVisor(work_dir=work, program=RUNSC, dns=("192.0.2.1",))
    done = _sandboxed(
        mechanism, ProcessScope(readable=(*SYSTEM, Path(sys.base_prefix).resolve()), loopback_ports=(echo_port,)),
        "mkdir -p /run/host-loopback/keep/sub 2>/dev/null && chmod 000 /run/host-loopback/keep; "
        "test -e /run/host-loopback/keep || echo nothing-made",
    )
    assert done.returncode == 0 and "nothing-made" in done.stdout, done.stderr
    assert not any(work.iterdir())


@needs_runsc
@pytest.mark.timeout(120)
def test_one_sandbox_does_not_see_anothers_description_by_any_name(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    data = root / "data"
    work = data / "sandboxes"
    (root / "alias").symlink_to(data)
    mechanism = GVisor(work_dir=work, program=RUNSC, network="host")
    other = subprocess.Popen(
        mechanism.launcher_command(ProcessScope(readable=SYSTEM, no_tcp=True), ["sh", "-c", "echo up; sleep 300"]),
        stdout=subprocess.PIPE, env={**os.environ, "OTHERS_TOKEN": "not-for-a-neighbour"},
    )
    try:
        assert other.stdout is not None and other.stdout.readline() == b"up\n"
        done = _sandboxed(
            mechanism, ProcessScope(readable=(*SYSTEM, root / "alias"), writable=(data,), no_tcp=True),
            f"ls {work} | wc -l; ls {root}/alias/sandboxes | wc -l; "
            f"cat {work}/*/config.json {root}/alias/sandboxes/*/config.json 2>/dev/null | grep -c OTHERS_TOKEN",
        )
        assert done.stdout.split() == ["0", "0", "0"], (done.stdout, done.stderr)
    finally:
        other.send_signal(signal.SIGTERM)
        other.wait(timeout=30)


@needs_runsc
@pytest.mark.timeout(120)
def test_a_machine_that_starts_a_sandbox_says_so(tmp_path: Path) -> None:
    mechanism = GVisor(work_dir=tmp_path.resolve() / "work", program=RUNSC, network="host")
    mechanism.check_available()
    assert mechanism.described().startswith("gVisor release 20")
