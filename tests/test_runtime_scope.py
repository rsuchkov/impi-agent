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
