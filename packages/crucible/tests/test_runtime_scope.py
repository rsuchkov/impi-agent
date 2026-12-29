# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a confined runtime process may read beyond the application's scope."""

from pathlib import Path

import pytest

from crucible.confinement import ProcessScope
from crucible.runtimes.common.scope import (
    install_roots,
    resolver_files,
    runtime_scope,
)


def test_a_resolver_config_linked_out_of_etc_is_readable(tmp_path: Path) -> None:
    target = tmp_path / "run" / "stub-resolv.conf"
    target.parent.mkdir()
    target.write_text("nameserver 127.0.0.53\n")
    link = tmp_path / "resolv.conf"
    link.symlink_to(target)
    assert resolver_files(link) == [target]


def test_a_resolver_config_that_is_a_plain_file_adds_nothing(tmp_path: Path) -> None:
    plain = tmp_path / "resolv.conf"
    plain.write_text("nameserver 192.0.2.1\n")
    assert resolver_files(plain) == []
    assert resolver_files(tmp_path / "missing.conf") == []


def test_the_runtime_scope_reads_the_resolver_file() -> None:
    scope = runtime_scope(ProcessScope(readable=(), writable=()), program="node", granted={}, env={})
    for path in resolver_files():
        assert path in scope.readable


def test_a_lone_binary_opens_nothing_beside_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``~/.local/bin/<program>`` must not make ``~/.local`` readable; a program
    in a package of its own, or in a node_modules tree, needs its neighbours."""
    def program(path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return path

    monkeypatch.setenv("PATH", "")
    lone = program(tmp_path / ".local" / "bin" / "agy")
    assert install_roots(str(lone)) == [lone]
    packaged = program(tmp_path / "bundle" / "tool")
    (packaged.parent / "package.json").write_text("{}")
    assert install_roots(str(packaged)) == [packaged.parent]
    module = program(tmp_path / "lib" / "node_modules" / "pkg" / "dist" / "cli.js")
    assert install_roots(str(module)) == [tmp_path / "lib", module.parent.parent]


def test_the_loopback_services_a_process_is_pointed_at_are_named_restricted_network_or_not() -> None:
    """A mechanism that gives the process a network of its own carries these
    to it — so they are named even where no port restricts anything."""
    env = {"TOOL_URL": "http://127.0.0.1:8422", "BROKER": "https://broker.internal:8200", "WORD": "x"}
    urls = ["http://localhost:9222/mcp"]
    open_ = runtime_scope(ProcessScope(), program="true", granted={}, env=env, urls=urls)
    assert open_.tcp_ports == () and open_.loopback_ports == (8422, 9222)
    restricted = runtime_scope(
        ProcessScope(tcp_ports=(443,), loopback_ports=(7000,)), program="true", granted={}, env=env, urls=urls,
    )
    assert restricted.tcp_ports == (443, 8422, 8200, 9222)
    # What the application named for it — its loopback ports and the ports it
    # may connect to anywhere — and the loopback services it is pointed at;
    # not 8200, which is a remote service's port and nothing of this machine.
    assert restricted.loopback_ports == (7000, 443, 8422, 9222)
