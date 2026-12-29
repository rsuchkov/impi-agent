# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ChatFileService: resolve the conversation, police the path, post the file."""

from pathlib import Path

import pytest

from crucible.interactions.files import ChatFileService, default_roots
from crucible.ports.chat.files import FileError
from crucible.ports.chat.types import KIND_DM, KIND_THREAD
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.chat import FakeChat
from crucible.testing.presence import presence_of

MB = 1024 * 1024


def _service(
    store: SqlStore, chat: FakeChat, roots: tuple[Path, ...], *, max_bytes: int = MB, turns=None
) -> ChatFileService:
    return ChatFileService(
        presence_of(chat), store, {"assistant": roots}, max_bytes=max_bytes, turns=turns
    )


async def test_a_file_lands_in_the_thread_the_turn_runs_in(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    try:
        record, _ = await store.get_or_create("assistant", "ch1", "root1", KIND_THREAD)
        chart = tmp_path / "chart.png"
        chart.write_bytes(b"PNGDATA")
        svc = _service(store, chat, (tmp_path,))

        sent = await svc.send(
            "assistant", record.runtime_session_id, [str(chart)], text="here it is"
        )

        assert sent == ["chart.png"]
        (ref, files, text) = chat.posted_files[0]
        assert ref.channel_id == "ch1" and ref.thread_root_id == "root1"
        assert text == "here it is"
        assert (files[0].name, files[0].data, files[0].mime) == (
            "chart.png", b"PNGDATA", "image/png",
        )
    finally:
        await store.close()


async def test_a_dm_gets_the_file_top_level(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        note = tmp_path / "note.txt"
        note.write_text("hello")

        await _service(store, chat, (tmp_path,)).send(
            "assistant", record.runtime_session_id, [str(note)]
        )

        (ref, _, _) = chat.posted_files[0]
        assert ref.thread_root_id == ""
    finally:
        await store.close()


async def test_a_path_outside_the_agents_roots_is_refused(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        allowed = tmp_path / "workspace"
        allowed.mkdir()
        secret = tmp_path / "secret.env"
        secret.write_text("TOKEN=x")

        with pytest.raises(FileError, match="outside"):
            await _service(store, chat, (allowed,)).send(
                "assistant", record.runtime_session_id, [str(secret)]
            )

        assert chat.posted_files == []
    finally:
        await store.close()


async def test_a_symlink_cannot_lead_out_of_the_roots(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        allowed = tmp_path / "workspace"
        allowed.mkdir()
        secret = tmp_path / "secret.env"
        secret.write_text("TOKEN=x")
        (allowed / "innocent.txt").symlink_to(secret)

        with pytest.raises(FileError, match="outside"):
            await _service(store, chat, (allowed,)).send(
                "assistant", record.runtime_session_id, [str(allowed / "innocent.txt")]
            )
    finally:
        await store.close()


async def test_a_missing_file_and_an_oversized_one_say_why(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        big = tmp_path / "big.bin"
        big.write_bytes(b"x" * 20)
        svc = _service(store, chat, (tmp_path,), max_bytes=8)

        with pytest.raises(FileError, match="no such file"):
            await svc.send("assistant", record.runtime_session_id, [str(tmp_path / "nope")])
        with pytest.raises(FileError, match="over the"):
            await svc.send("assistant", record.runtime_session_id, [str(big)])
    finally:
        await store.close()


async def test_an_unresolvable_conversation_is_reported_not_swallowed(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    try:
        note = tmp_path / "note.txt"
        note.write_text("hi")

        with pytest.raises(FileError, match="conversation"):
            await _service(store, chat, (tmp_path,)).send(
                "assistant", "assistant--never-seen", [str(note)]
            )
    finally:
        await store.close()


async def test_more_files_than_one_message_can_carry_is_refused(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        paths = []
        for index in range(6):
            path = tmp_path / f"f{index}.txt"
            path.write_text("x")
            paths.append(str(path))

        with pytest.raises(FileError, match="at most"):
            await _service(store, chat, (tmp_path,)).send(
                "assistant", record.runtime_session_id, paths
            )
    finally:
        await store.close()


def test_default_roots_are_the_profile_and_its_attachments_and_not_tmp(tmp_path: Path) -> None:
    profile = tmp_path / "agents" / "assistant"
    profile.mkdir(parents=True)
    attachments = tmp_path / "data" / "attachments" / "assistant"
    attachments.mkdir(parents=True)

    roots = default_roots(profile, attachments)

    assert profile.resolve() in roots
    assert attachments.resolve() in roots
    assert len(roots) == 2  # not the system temp directory: every process shares it


async def test_a_file_lands_in_the_thread_a_direct_message_is_answered_in(tmp_path: Path) -> None:
    from crucible.ports.turn import TurnPlace
    from crucible.turns import TurnRegistry

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, turns = FakeChat(), TurnRegistry()
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mattermost")
        chart = tmp_path / "chart.png"
        chart.write_bytes(b"PNGDATA")
        svc = _service(store, chat, (tmp_path,), turns=turns)
        async with turns.bind(record.runtime_session_id, None, place=TurnPlace("mattermost", "p1")):
            await svc.send("assistant", record.runtime_session_id, [str(chart)])
        assert chat.posted_files[0][0].thread_root_id == "p1"
        await svc.send("assistant", record.runtime_session_id, [str(chart)])  # between turns: the DM's top
        assert chat.posted_files[1][0].thread_root_id == ""
    finally:
        await store.close()


async def test_a_file_of_another_conversation_of_the_agents_is_not_sent(tmp_path: Path) -> None:
    """One agent, many people: a path under the agent's attachment tree goes
    only from this conversation's directory, or the tree's top."""
    from crucible.ports.conversation import SessionConversation

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    tree = tmp_path / "attachments" / "assistant"
    mine, theirs = tree / "dm1", tree / "dm2"
    for directory in (mine, theirs):
        directory.mkdir(parents=True)
        (directory / "report.pdf").write_bytes(b"PDF")
    (tree / "made.csv").write_text("a,b")

    async def conversations(agent: str, runtime_session_id: str) -> SessionConversation:
        return SessionConversation(channel_id="dm1", user_id="u1", files_dir=mine)

    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mattermost")
        svc = ChatFileService(
            presence_of(chat), store, {"assistant": (tree,)}, max_bytes=1000,
            attachments_dir_of=lambda agent: tmp_path / "attachments" / agent, conversations=conversations,
        )
        assert await svc.send("assistant", record.runtime_session_id, [str(mine / "report.pdf")]) == ["report.pdf"]
        assert await svc.send("assistant", record.runtime_session_id, [str(tree / "made.csv")]) == ["made.csv"]
        with pytest.raises(FileError, match="another conversation's"):
            await svc.send("assistant", record.runtime_session_id, [str(theirs / "report.pdf")])
    finally:
        await store.close()


async def test_a_file_in_the_folder_the_turn_works_in_may_be_sent_during_that_turn(tmp_path: Path) -> None:
    from crucible.ports.turn import TurnPlace, TurnScope
    from crucible.turns import TurnRegistry

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, turns = FakeChat(), TurnRegistry()
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "build.log").write_text("ok")
    profile = tmp_path / "agents" / "assistant"
    profile.mkdir(parents=True)
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mattermost")
        svc = _service(store, chat, (profile,), turns=turns)
        scope = TurnScope(turn_id="t1", cwd=str(folder))
        async with turns.bind(record.runtime_session_id, scope, place=TurnPlace("mattermost")):
            assert await svc.send("assistant", record.runtime_session_id, [str(folder / "build.log")]) == ["build.log"]
        with pytest.raises(FileError, match="outside the directories"):
            await svc.send("assistant", record.runtime_session_id, [str(folder / "build.log")])  # the turn is over
    finally:
        await store.close()
