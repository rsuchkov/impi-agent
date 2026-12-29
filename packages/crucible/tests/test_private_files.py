# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the engine keeps on disk is its owner's alone, whatever the umask."""

import os
import stat
from pathlib import Path

import pytest

from crucible.attachments import AttachmentStore
from crucible.ports.chat.types import KIND_DM
from crucible.private_files import private_dir, private_file, write_private
from crucible.runtimes.pi.hosts.local import LocalHost
from crucible.runtimes.pi.spawn import SpawnRequest
from crucible.store.sql import SqlStore, sqlite_url
from crucible.tools.registry import ToolRegistry


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(autouse=True)
def _permissive_umask():
    """The case that matters: a process whose umask would leave things readable."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)


def test_a_private_directory_is_narrowed_even_when_it_already_existed(tmp_path: Path) -> None:
    wide = tmp_path / "a" / "b"
    wide.mkdir(parents=True)
    wide.chmod(0o755)
    assert _mode(private_dir(wide)) == 0o700
    assert _mode(tmp_path / "a") == 0o755  # the parent keeps what it had


def test_a_private_file_keeps_its_content_and_loses_its_readers(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_text("kept")
    path.chmod(0o644)
    assert _mode(private_file(path)) == 0o600 and path.read_text() == "kept"
    assert _mode(write_private(tmp_path / "new", "x")) == 0o600
    assert write_private(tmp_path / "new", "longer").read_text() == "longer"
    assert write_private(tmp_path / "new", "s").read_text() == "s"  # replaced, not overwritten in part


def test_conversation_memory_is_the_owners_alone(tmp_path: Path) -> None:
    request = SpawnRequest(
        agent="assistant", profile_dir=tmp_path, session_dir=tmp_path / "s", session_id="assistant--c1"
    )
    resolved = LocalHost._session_dir(request)
    assert resolved is not None and _mode(resolved) == 0o700 and _mode(resolved.parent) == 0o700


async def test_the_inventory_and_its_write_ahead_log_are_the_owners_alone(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        assert _mode(tmp_path / "db.sqlite") == 0o600
        for sibling in tmp_path.glob("db.sqlite-*"):
            assert _mode(sibling) == 0o600, sibling.name
    finally:
        await store.close()


def test_a_tool_manifest_is_the_owners_alone(tmp_path: Path) -> None:
    path = ToolRegistry(()).write_manifest(tmp_path / "manifests", "assistant", ())
    assert _mode(path) == 0o600 and _mode(path.parent) == 0o700


async def test_what_people_sent_is_the_owners_alone(tmp_path: Path) -> None:
    store = AttachmentStore(tmp_path / "files", max_bytes=1024)
    saved = await store.save("assistant", "dm1", "note.txt", b"hello", key="k1")
    assert _mode(Path(saved.path)) == 0o600
    assert _mode(Path(saved.path).parent) == 0o700


def test_a_planted_link_is_not_written_through(tmp_path: Path) -> None:
    """A volume an agent can write may hold a link where the engine is about to
    put files; the engine refuses rather than act on whatever it points at."""
    target = tmp_path / "elsewhere"
    target.mkdir()
    target.chmod(0o755)
    (tmp_path / "conv").symlink_to(target)
    with pytest.raises(OSError, match="symbolic link"):
        private_dir(tmp_path / "conv")
    assert _mode(target) == 0o755
    (tmp_path / "f").symlink_to(target / "victim")
    with pytest.raises(OSError):
        private_file(tmp_path / "f")
    with pytest.raises(OSError):
        write_private(tmp_path / "f", "planted")  # refused at the open the write goes through
    assert not (target / "victim").exists()
