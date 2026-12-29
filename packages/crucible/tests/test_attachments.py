# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AttachmentStore: where files that arrive with a message land on disk."""

import json
import logging
import os
import time
from pathlib import Path

import pytest

from crucible.attachments import (
    STASH_ENTRIES,
    AttachmentStore,
    AttachmentTooLarge,
    IncomingFile,
    safe_name,
)
from crucible.content_types import sniff_image
from crucible.ports.chat.types import Attachment
from crucible.ports.stash import Stashed, StashError

MB = 1024 * 1024


def _store(tmp_path: Path, *, max_bytes: int = MB) -> AttachmentStore:
    return AttachmentStore(tmp_path / "attachments", max_bytes=max_bytes)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),  # traversal can't survive a basename
        ("C:\\Users\\me\\photo.png", "photo.png"),
        ("", "file"),
        ("...", "file"),
        ("wild name?*.txt", "wild name_.txt"),
    ],
)
def test_safe_name(given: str, expected: str) -> None:
    assert safe_name(given) == expected


def test_long_name_is_capped_but_keeps_its_extension() -> None:
    name = safe_name("x" * 300 + ".png")
    assert len(name) <= 80
    assert name.endswith(".png")


async def test_save_lands_under_agent_and_conversation(tmp_path: Path) -> None:
    store = _store(tmp_path)

    saved = await store.save("assistant", "conv-1", "screen.png", b"bytes", key="f7")

    path = Path(saved.path)
    assert path.read_bytes() == b"bytes"
    assert path.parent == tmp_path / "attachments" / "assistant" / "conv-1"
    assert path.name == "f7-screen.png"
    assert saved.name == "screen.png"
    assert saved.size == 5


async def test_same_key_is_the_same_file_not_a_second_copy(tmp_path: Path) -> None:
    # A platform that redelivers a message must not multiply its attachments.
    store = _store(tmp_path)

    first = await store.save("assistant", "conv-1", "a.png", b"same", key="f7")
    second = await store.save("assistant", "conv-1", "a.png", b"same", key="f7")

    assert first.path == second.path
    assert len(list((tmp_path / "attachments" / "assistant" / "conv-1").iterdir())) == 1


async def test_unkeyed_saves_do_not_collide(tmp_path: Path) -> None:
    store = _store(tmp_path)

    first = await store.save("assistant", "conv-1", "a.png", b"one")
    second = await store.save("assistant", "conv-1", "a.png", b"two")

    assert first.path != second.path


async def test_oversized_file_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path, max_bytes=8)

    with pytest.raises(AttachmentTooLarge):
        await store.save("assistant", "conv-1", "big.bin", b"x" * 9)


async def test_save_many_keeps_the_mime_and_skips_what_it_cannot_store(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, max_bytes=8)

    saved = await store.save_many(
        "assistant",
        "conv-1",
        [
            IncomingFile(name="ok.png", data=b"small", mime="image/png", key="f1"),
            IncomingFile(name="big.bin", data=b"x" * 9, mime="application/zip", key="f2"),
        ],
    )

    assert [(a.name, a.mime) for a in saved] == [("ok.png", "image/png")]


async def test_forgetting_a_conversation_takes_its_files_its_record_and_nothing_else(tmp_path: Path) -> None:
    """A conversation's directory, files the agent made in it included, and its
    record of what arrived go together; the neighbour's stay. The agent's own
    directory goes only when that emptied it."""
    store = _store(tmp_path)
    gone = await store.save_many("assistant", "old-conv", [IncomingFile("a.png", b"x", "image/png", key="f1")])
    kept = await store.save_many("assistant", "new-conv", [IncomingFile("b.png", b"y", "image/png", key="f2")])
    (Path(gone[0].path).parent / "made-by-the-agent.txt").write_text("report")
    record_of_gone = tmp_path / "attachments" / ".received" / "assistant" / "old-conv.jsonl"
    assert record_of_gone.is_file()

    assert await store.forget("assistant", "old-conv") == 2
    assert not Path(gone[0].path).parent.exists() and not record_of_gone.exists()
    assert Path(kept[0].path).is_file() and (record_of_gone.parent / "new-conv.jsonl").is_file()
    assert await store.forget("assistant", "old-conv") == 0  # nothing left to take
    assert await store.forget("assistant", "new-conv") == 1
    assert (tmp_path / "attachments" / "assistant").is_dir()  # the agent's own directory stays: the engine named it to the process
    assert not (tmp_path / "attachments" / ".received" / "assistant").exists()  # the records' directory went


async def test_a_conversation_over_its_cap_loses_its_oldest_files_never_the_new_one(tmp_path: Path) -> None:
    """The conversation's cap evicts by age: the oldest files go first, the
    agent's own among them, their record lines with them; the file just saved
    is never evicted, and a neighbour conversation is not touched."""
    store = AttachmentStore(tmp_path / "attachments", max_bytes=100, conversation_max_bytes=250)
    first, second = await store.save_many("assistant", "dm", [
        IncomingFile("first.bin", b"1" * 100, "application/octet-stream", key="f1"),
        IncomingFile("second.bin", b"2" * 100, "application/octet-stream", key="f2"),
    ])
    made = Path(first.path).parent / "made-by-the-agent.txt"
    made.write_bytes(b"m" * 30)
    for i, path in enumerate([first.path, made, second.path]):  # oldest first, whatever the clock said
        os.utime(path, (1_700_000_000 + i, 1_700_000_000 + i))
    (neighbour,) = await store.save_many("assistant", "other", [IncomingFile("n.bin", b"n" * 100, "application/octet-stream", key="f9")])
    record = tmp_path / "attachments" / ".received" / "assistant" / "dm.jsonl"
    assert record.read_text().count("\n") == 2

    (third,) = await store.save_many("assistant", "dm", [IncomingFile("third.bin", b"3" * 100, "application/octet-stream", key="f3")])

    assert not Path(first.path).exists()  # 330 held: the oldest goes, and 230 fits
    assert made.is_file() and Path(second.path).is_file() and Path(third.path).is_file() and Path(neighbour.path).is_file()
    lines = record.read_text().splitlines()
    assert len(lines) == 2 and all("first.bin" not in line for line in lines)  # the record follows
    # The cap is per conversation: what the agent writes there is counted and evicted the same way.
    big = Path(third.path).parent / "big-report.bin"
    big.write_bytes(b"r" * 100)
    (fourth,) = await store.save_many("assistant", "dm", [IncomingFile("fourth.bin", b"4" * 100, "application/octet-stream", key="f4")])
    assert not made.exists() and not Path(second.path).exists() and not Path(third.path).exists()  # 430: oldest first, until 200
    assert big.is_file() and Path(fourth.path).is_file()
    assert [json.loads(line)["name"] for line in record.read_text().splitlines()] == ["fourth.bin"]
    # No cap: nothing is ever evicted.
    free = AttachmentStore(tmp_path / "free", max_bytes=100)
    for i in range(5):
        await free.save("assistant", "dm", f"{i}.bin", b"x" * 100, key=f"k{i}")
    assert len(list((tmp_path / "free" / "assistant" / "dm").iterdir())) == 5


def test_a_conversation_cap_below_the_file_cap_is_refused() -> None:
    from crucible.config import Settings

    with pytest.raises(ValueError, match="ATTACHMENT_CONVERSATION_MAX_MB .* or at least ATTACHMENT_MAX_MB"):
        Settings(_env_file=None, attachment_max_mb=20, attachment_conversation_max_mb=10)  # pyright: ignore[reportCallIssue]
    assert Settings(_env_file=None, attachment_max_mb=20, attachment_conversation_max_mb=0).attachment_conversation_max_mb == 0  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="must be 0 .no cap. or at least"):
        Settings(_env_file=None, attachment_conversation_max_mb=-1)  # pyright: ignore[reportCallIssue]
    assert Settings(_env_file=None, attachment_max_mb=1).attachment_max_bytes == 1024 * 1024  # pyright: ignore[reportCallIssue]
    assert Settings(_env_file=None).attachment_conversation_max_mb == 200.0  # pyright: ignore[reportCallIssue]


async def test_a_directory_the_agent_closed_to_itself_is_still_forgotten_and_counted_truly(tmp_path: Path) -> None:
    """An agent's process runs as the engine's user; a mode it set on its
    conversation directory (or a subdirectory it hid files in) does not keep
    the files past forgetting, and the count says what went, not what was there."""
    store = _store(tmp_path)
    (saved,) = await store.save_many("assistant", "dm", [IncomingFile("a.pdf", b"a", "application/pdf", key="f1")])
    hidden = Path(saved.path).parent / "kept" / "deep"
    hidden.mkdir(parents=True)
    (hidden / "b.txt").write_text("b")
    os.chmod(hidden, 0o000)
    os.chmod(hidden.parent, 0o500)
    os.chmod(Path(saved.path).parent, 0o500)
    try:
        assert await store.forget("assistant", "dm") == 2
    finally:
        for d in (Path(saved.path).parent, hidden.parent, hidden):
            if d.exists():
                os.chmod(d, 0o700)
    assert not Path(saved.path).parent.exists()
    assert not (tmp_path / "attachments" / ".received" / "assistant" / "dm.jsonl").exists()


async def test_what_could_not_be_removed_is_not_counted_as_forgotten(tmp_path: Path, monkeypatch, caplog) -> None:
    import crucible.attachments as module

    store = _store(tmp_path)
    (saved,) = await store.save_many("assistant", "dm", [IncomingFile("a.pdf", b"a", "application/pdf", key="f1")])
    monkeypatch.setattr(module.shutil, "rmtree", lambda *args, **kwargs: None)  # a removal that silently fails
    with caplog.at_level(logging.WARNING):
        assert await store.forget("assistant", "dm") == 0
    assert "1 file(s) of" in caplog.text and "could not be removed" in caplog.text
    assert Path(saved.path).is_file()


async def test_the_store_lists_its_conversation_directories_and_when_each_was_last_written(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert await store.conversation_dirs() == []
    a = await store.save("assistant", "c:1", "a.png", b"x", key="f1")  # a digest in the name
    (b,) = await store.save_many("support", "dm", [IncomingFile("b.png", b"y", "image/png", key="f2")])  # with a record
    dirs = await store.conversation_dirs()
    assert dirs == sorted([Path(a.path).parent, Path(b.path).parent])
    assert ".received" not in {d.parent.name for d in dirs}
    aged = time.time() - 30 * 86400
    os.utime(Path(a.path), (aged, aged))
    os.utime(Path(a.path).parent, (aged, aged))
    assert await store.newest_mtime(Path(a.path).parent) == pytest.approx(aged, abs=2)
    later = Path(a.path).parent / "fresh.txt"
    later.write_text("new")
    assert await store.newest_mtime(Path(a.path).parent) > aged + 86400  # the newest file counts
    assert await store.forget_dir(Path(a.path).parent) == 2
    for wrong in (tmp_path, tmp_path / "attachments", tmp_path / "attachments" / "assistant", tmp_path / "attachments" / ".received" / "x"):
        with pytest.raises(ValueError):
            await store.forget_dir(wrong)  # not a conversation's directory: nothing above one is ever removed
    assert (tmp_path / "attachments" / "support").is_dir()


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"\x89PNG\r\n\x1a\n" + b"rest", "image/png"),
        (b"\xff\xd8\xff\xe0" + b"rest", "image/jpeg"),
        (b"GIF89a" + b"rest", "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"RIFF\x00\x00\x00\x00WAVEfmt ", ""),  # a RIFF container, but audio
        (b"%PDF-1.7", ""),
        (b"", ""),
    ],
)
def test_sniff_image_reads_the_bytes_not_the_label(data: bytes, expected: str) -> None:
    assert sniff_image(data) == expected


def test_two_conversation_ids_never_share_a_directory(tmp_path: Path) -> None:
    """A caller that picks its own ids (a WebSocket service, an http realm) must
    not reach another's directory by spelling an id that cleans to the same
    name: a process confined to its conversation is given that directory."""
    store = _store(tmp_path)
    victim = store.conversation_dir("assistant", "svcB:conv42")
    forged = store.conversation_dir("assistant", "evil:x/svcB_conv42")
    assert victim != forged
    assert store.conversation_dir("assistant", "a:b") != store.conversation_dir("assistant", "a_b")
    # A platform id that is already a safe name stays as it is.
    assert store.conversation_dir("assistant", "q7x3k9m2p4").name == "q7x3k9m2p4"
    assert len(store.conversation_dir("assistant", "w:" + "x" * 300).name) <= 80


async def test_what_arrived_is_recorded_beside_the_conversations_directory_with_its_digest(tmp_path: Path) -> None:
    """A tool that hands a person's file on asks the record, not the directory:
    the directory holds what tools wrote too, and the agent's process may write
    there. The record lives beside it, where that process cannot."""
    import hashlib

    from crucible.ports.attachments import ReceivedFileChanged, ReceivedFileGone

    store = _store(tmp_path)
    saved = await store.save_many("assistant", "conv-1", [
        IncomingFile(name="invoice.pdf", data=b"%PDF-1.4 hello", mime="application/pdf", key="f1"),
        IncomingFile(name="photo.png", data=b"\x89PNG\r\n\x1a\nabc", mime="image/png", key="f2"),
    ])
    files_dir = store.conversation_dir("assistant", "conv-1")
    received = store.received_files_for(files_dir)
    listed = await received.list()
    assert [(r.name, r.mime, r.size) for r in listed] == [("invoice.pdf", "application/pdf", 14), ("photo.png", "image/png", 11)]
    assert listed[0].path == saved[0].path and listed[0].sha256 == hashlib.sha256(b"%PDF-1.4 hello").hexdigest()
    assert listed[0].received_at
    record = store.root / ".received" / "assistant" / "conv-1.jsonl"
    assert record.is_file()  # outside every agent's tree: no confinement level hands an agent's process this file
    assert not record.is_relative_to(store.dir_for("assistant"))
    assert not any(child.name.endswith(".jsonl") for child in files_dir.iterdir())
    # A redelivery (the same key) is not a second line.
    await store.save_many("assistant", "conv-1", [IncomingFile(name="invoice.pdf", data=b"%PDF-1.4 hello", mime="application/pdf", key="f1")])
    assert len(await received.list()) == 2
    # Reading checks the file is still the one that arrived.
    assert await received.read(listed[0]) == b"%PDF-1.4 hello"
    Path(listed[0].path).write_bytes(b"%PDF-1.4 hellO")  # the agent's process rewrote it (same size)
    with pytest.raises(ReceivedFileChanged):
        await received.read(listed[0])
    Path(listed[1].path).unlink()
    with pytest.raises(ReceivedFileGone):
        await received.read(listed[1])
    # A file in the directory that nobody sent — a tool wrote it — is not a received file.
    stray = files_dir / "made-by-a-tool.txt"
    stray.write_bytes(b"x")
    from crucible.ports.attachments import ReceivedFile

    with pytest.raises(ReceivedFileChanged):
        await received.read(ReceivedFile(str(stray), "made-by-a-tool.txt", "text/plain", 1, hashlib.sha256(b"x").hexdigest(), ""))
    # A symlink standing where the file was: not the file.
    Path(listed[0].path).unlink()
    other = tmp_path / "elsewhere.pdf"
    other.write_bytes(b"%PDF-1.4 hello")
    os.symlink(other, listed[0].path)
    with pytest.raises(ReceivedFileChanged):
        await received.read(listed[0])
    # A conversation that received nothing.
    assert await store.received_files_for(store.conversation_dir("assistant", "conv-9")).list() == ()


async def test_a_file_saved_under_one_key_is_adopted_into_the_conversation_as_keyed_with_its_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    (saved,) = await store.save_many("assistant", "D1", [IncomingFile(name="notes.txt", data=b"abc", mime="text/plain", key="F1")])
    adopted = await store.adopt("assistant", "task-7", saved)
    assert Path(adopted.path).parent == store.conversation_dir("assistant", "task-7")
    assert (adopted.name, adopted.mime, adopted.size) == ("notes.txt", "text/plain", 3) and Path(adopted.path).read_bytes() == b"abc"
    assert not Path(saved.path).exists()
    # The record moved with it: the new conversation received it, the old one no longer lists it.
    assert [r.path for r in await store.received_files_for(store.conversation_dir("assistant", "task-7")).list()] == [adopted.path]
    assert await store.received_files_for(store.conversation_dir("assistant", "D1")).list() == ()
    assert not store.conversation_dir("assistant", "D1").exists()  # the gateway's directory, emptied by the move, is gone
    assert not (store.root / ".received" / "assistant" / "D1.jsonl").exists()  # and its record with it
    assert await store.received_files_for(store.conversation_dir("assistant", "task-7")).read((await store.received_files_for(store.conversation_dir("assistant", "task-7")).list())[0]) == b"abc"
    # Already there: itself. Not this store's: itself.
    assert await store.adopt("assistant", "task-7", adopted) == adopted
    (tmp_path / "elsewhere.txt").write_bytes(b"not the store's")
    elsewhere = Attachment(name="x", path=str(tmp_path / "elsewhere.txt"), mime="", size=15)
    assert await store.adopt("assistant", "task-7", elsewhere) == elsewhere
    assert (tmp_path / "elsewhere.txt").is_file()  # left where it was, not pulled into a conversation


async def test_a_pipe_or_a_directory_standing_where_the_file_was_is_not_read(tmp_path: Path) -> None:
    """The checks and the read happen on one descriptor: a FIFO swapped in
    where the file was cannot hold the engine, a directory is not a file."""
    from crucible.ports.attachments import ReceivedFileChanged

    store = _store(tmp_path)
    (saved,) = await store.save_many("assistant", "conv-1", [IncomingFile(name="a.txt", data=b"abc", mime="text/plain", key="f1")])
    received = store.received_files_for(store.conversation_dir("assistant", "conv-1"))
    (record,) = await received.list()
    Path(saved.path).unlink()
    os.mkfifo(saved.path)
    with pytest.raises(ReceivedFileChanged):
        await received.read(record)
    os.unlink(saved.path)
    Path(saved.path).mkdir()
    with pytest.raises(ReceivedFileChanged):
        await received.read(record)


async def test_a_conversations_stash_keeps_values_and_their_mark_and_nothing_of_anothers(tmp_path: Path) -> None:
    store = _store(tmp_path, max_bytes=1000)
    mine = store.stash_for(store.conversation_dir("assistant", "c1"))
    theirs = store.stash_for(store.conversation_dir("assistant", "c2"))
    plain = await mine.put('{"total": 3}', untrusted=False)
    quoted = await mine.put('["a stranger wrote this"]', untrusted=True)
    assert await mine.get(plain) == Stashed(stash_id=plain, text='{"total": 3}', untrusted=False)
    assert (await mine.get(quoted)).untrusted
    for wrong in (plain, "../../c2/x", "", "zz" * 6):
        with pytest.raises(StashError):
            await theirs.get(wrong)
    with pytest.raises(StashError, match="at most 1000"):
        await mine.put("x" * 1001, untrusted=False)
    # Out of the agent's tree, as the record is: what it may write is not where
    # the mark is kept.
    assert len(list((tmp_path / "attachments" / ".stash" / "assistant" / "c1").glob("*.json"))) == 2
    assert not list(store.dir_for("assistant").rglob("*.json"))


async def test_the_stash_keeps_its_newest_entries(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stash = store.stash_for(store.conversation_dir("assistant", "c1"))
    ids = []
    for n in range(STASH_ENTRIES + 2):
        ids.append(await stash.put(str(n), untrusted=False))
        time.sleep(0.002)  # distinct times: the oldest is the one written first
    for gone in ids[:2]:
        with pytest.raises(StashError):
            await stash.get(gone)
    assert (await stash.get(ids[-1])).text == str(STASH_ENTRIES + 1)


async def test_forgetting_a_conversation_takes_its_stash(tmp_path: Path) -> None:
    store = _store(tmp_path)
    stash = store.stash_for(store.conversation_dir("assistant", "c1"))
    kept = store.stash_for(store.conversation_dir("assistant", "c2"))
    gone_id = await stash.put("1", untrusted=False)
    kept_id = await kept.put("2", untrusted=False)
    await store.forget("assistant", "c1")
    with pytest.raises(StashError):
        await stash.get(gone_id)
    assert (await kept.get(kept_id)).text == "2"
    assert not (tmp_path / "attachments" / ".stash" / "assistant" / "c1").exists()
