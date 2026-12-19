"""What a confined runtime process may read beyond the application's scope."""

from pathlib import Path

from crucible.confinement import ProcessScope
from crucible.runtimes.common.scope import resolver_files, runtime_scope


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
