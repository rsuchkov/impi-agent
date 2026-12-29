# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Forgetting conversations by age, and the runtime's storage at startup."""

import argparse
import logging
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from crucible.attachments import AttachmentStore, IncomingFile
from crucible.config import Settings
from crucible.ports.chat.types import KIND_DM
from crucible.runtime_storage import prepare_runtime_storage
from crucible.runtimes.common.memory import move_memory_root
from crucible.runtimes.pi.storage import (
    RUNTIME_AGENT_DIR_FILES,
    prepare_runtime_agent_dir,
    provide_model_definitions,
)
from crucible.session_retention import purge_idle
from crucible.store.base import SessionRecord, idle_before
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.sql import run_sql


async def test_idle_conversations_are_forgotten_record_and_files(tmp_path: Path) -> None:
    """The one place a conversation is forgotten by age: the command and an
    engine that purges at startup both call it."""
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        data_dir=str(tmp_path / "data"),
    )
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        old, _ = await store.get_or_create("assistant", "old", "old", KIND_DM)
        fresh, _ = await store.get_or_create("assistant", "fresh", "fresh", KIND_DM)
        long_ago = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        await run_sql(store, "UPDATE sessions SET last_active = ? WHERE conversation_id = ?", (long_ago, "old"),
        )
        sessions = settings.resolved_session_dir / "assistant"
        old_file = sessions / old.runtime_session_id / f"2026-01-01T00-00-00-000Z_{old.runtime_session_id}.jsonl"
        fresh_file = sessions / fresh.runtime_session_id / f"2026-01-01T00-00-00-000Z_{fresh.runtime_session_id}.jsonl"
        for path in (old_file, fresh_file):
            path.parent.mkdir(parents=True)
        old_file.write_text("{}")
        fresh_file.write_text("{}")

        files = AttachmentStore(tmp_path / "files", max_bytes=1024)
        (old_attachment,) = await files.save_many("assistant", "old", [IncomingFile("a.pdf", b"a", "application/pdf", key="f1")])
        (fresh_attachment,) = await files.save_many("assistant", "fresh", [IncomingFile("b.pdf", b"b", "application/pdf", key="f2")])

        forgotten = await purge_idle(settings.resolved_session_dir, store, days=30, attachments=files)
        assert [r.conversation_id for r in forgotten] == ["old"]
        assert not old_file.parent.exists() and fresh_file.exists()
        assert not Path(old_attachment.path).parent.exists() and Path(fresh_attachment.path).is_file()  # the files went too
        assert [r.conversation_id for r in await store.list("assistant")] == ["fresh"]
        assert await purge_idle(settings.resolved_session_dir, store, days=30) == []
    finally:
        await store.close()


async def test_a_record_whose_time_does_not_parse_is_kept_and_does_not_stop_the_sweep(
    tmp_path: Path,
) -> None:
    cutoff = datetime.now(timezone.utc)
    def rec(last: str) -> SessionRecord:
        return SessionRecord(agent="a", channel_id="c", conversation_id="x", kind="dm",
                             runtime_session_id="a--x", created_at=last, last_active=last)
    assert idle_before(rec("not a time"), cutoff) is False
    assert idle_before(rec("2020-01-01T00:00:00"), cutoff) is True  # naive: read as UTC
    assert idle_before(rec("2999-01-01T00:00:00+00:00"), cutoff) is False


async def test_the_engine_moves_old_memory_then_forgets_idle_conversations_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi-agent"))
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        data_dir=str(tmp_path / "data"), session_retention_days=30,
    )
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        old, _ = await store.get_or_create("assistant", "old", "old", KIND_DM)
        long_ago = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        await run_sql(store, "UPDATE sessions SET last_active = ? WHERE conversation_id = ?", (long_ago, "old"),
        )
        agent_dir = settings.resolved_session_dir / "assistant"
        agent_dir.mkdir(parents=True)
        flat = agent_dir / f"2026-01-01T00-00-00-000Z_{old.runtime_session_id}.jsonl"
        flat.write_text("{}")  # the layout before a directory per conversation
        kept = agent_dir / "2026-01-01T00-00-00-000Z_assistant--other.jsonl"
        kept.write_text("{}")

        files = AttachmentStore(tmp_path / "files", max_bytes=1024)
        (attachment,) = await files.save_many("assistant", "old", [IncomingFile("a.pdf", b"a", "application/pdf", key="f1")])

        await prepare_runtime_storage(settings, store, attachments=files)
        assert not flat.exists() and not (agent_dir / old.runtime_session_id).exists()  # moved, then forgotten
        assert not Path(attachment.path).exists()  # the store was handed through: the files went too
        assert (agent_dir / "assistant--other" / kept.name).is_file()  # moved, kept
        assert await store.list("assistant") == []
    finally:
        await store.close()


def test_the_agent_directory_gets_empty_private_stores_and_keeps_existing_ones(tmp_path: Path) -> None:
    # A confined runtime process may only read these files; it cannot create one.
    agent_dir = tmp_path / "pi" / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "auth.json").write_text('{"p": {"type": "api_key"}}')

    assert prepare_runtime_agent_dir(agent_dir)
    assert (agent_dir / "auth.json").read_text() == '{"p": {"type": "api_key"}}'  # untouched
    store = agent_dir / "models-store.json"
    # Empty: the runtime reads it as nothing yet, the installer as no login.
    assert store.read_bytes() == b""
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    assert prepare_runtime_agent_dir(agent_dir)  # again: nothing to do


def test_an_agent_directory_the_runtime_cannot_lock_in_is_an_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    for name in RUNTIME_AGENT_DIR_FILES:
        (agent_dir / name).touch()
    agent_dir.chmod(0o500)  # a read-only image's directory
    try:
        with caplog.at_level(logging.ERROR, logger="crucible.runtime_storage"):
            assert not prepare_runtime_agent_dir(agent_dir)
    finally:
        agent_dir.chmod(0o700)
    assert "point PI_CODING_AGENT_DIR at a writable directory" in caplog.text
    assert str(agent_dir) in caplog.text


async def test_a_forgotten_conversation_loses_its_own_tool_manifest_too(tmp_path: Path) -> None:
    from crucible.tool_manifests import forget_session_manifest, session_manifest_path

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        old, _ = await store.get_or_create("assistant", "old", "old", KIND_DM)
        long_ago = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        await run_sql(store, "UPDATE sessions SET last_active = ? WHERE conversation_id = ?", (long_ago, "old"),
        )
        manifests = tmp_path / "tool-manifests"
        manifest = session_manifest_path(manifests, "assistant", old.runtime_session_id)
        manifest.parent.mkdir(parents=True)
        manifest.write_text("[]")
        agents_own = manifests / "assistant.json"
        agents_own.write_text("[]")

        await purge_idle(tmp_path / "sessions", store, days=30, manifests_dir=manifests)

        assert not manifest.exists() and agents_own.exists()
        # Forgetting what is not there is not an error, nor is a bad id.
        assert forget_session_manifest(manifests, "assistant", old.runtime_session_id) is False
        assert forget_session_manifest(manifests, "assistant", "../assistant") is False
    finally:
        await store.close()


def test_the_applications_model_definitions_reach_the_agent_directory_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    source = tmp_path / "image" / "models.json"
    source.parent.mkdir()
    source.write_text('{"providers": {}}')

    assert provide_model_definitions(agent_dir, source) is True
    copied = agent_dir / "models.json"
    assert copied.read_text() == '{"providers": {}}'
    assert stat.S_IMODE(copied.stat().st_mode) == 0o600
    # An operator's edit is not overwritten by the image's copy.
    copied.write_text('{"providers": {"mine": {}}}')
    assert provide_model_definitions(agent_dir, source) is False
    assert copied.read_text() == '{"providers": {"mine": {}}}'
    # A source that is not there is said, not raised.
    with caplog.at_level(logging.WARNING):
        assert provide_model_definitions(tmp_path / "other", tmp_path / "nowhere.json") is False
    assert "no model definitions" in caplog.text


async def test_the_list_says_whether_a_conversation_s_memory_is_kept_whatever_keeps_it(tmp_path: Path, capsys) -> None:
    """A runtime's own memory files and a runtime's note of memory kept elsewhere
    alike: a conversation's directory holding anything is memory kept — and so
    is a runtime's note in the store of the session it resumes."""
    import argparse

    from crucible.sessions_cli import cmd_list

    settings = Settings(_env_file=None, data_dir=str(tmp_path / "data"))  # pyright: ignore[reportCallIssue]
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        files, _ = await store.get_or_create("assistant", "files", "files", KIND_DM)
        noted, _ = await store.get_or_create("assistant", "noted", "noted", KIND_DM)
        await store.get_or_create("assistant", "bare", "bare", KIND_DM)
        emptied, _ = await store.get_or_create("assistant", "emptied", "emptied", KIND_DM)
        for record, name in ((files, f"2026-01-01_{files.runtime_session_id}.jsonl"), (noted, "note.json")):
            kept = settings.resolved_session_dir / "assistant" / record.runtime_session_id / name
            kept.parent.mkdir(parents=True)
            kept.write_text("{}")
        (settings.resolved_session_dir / "assistant" / emptied.runtime_session_id).mkdir(parents=True)
        stored, _ = await store.get_or_create("assistant", "stored", "stored", KIND_DM)
        await store.note_resume_id("assistant", stored.runtime_session_id, "sess-1")
        # A mode a client chose, with no session id to resume: nothing kept.
        moded, _ = await store.get_or_create("assistant", "moded", "moded", KIND_DM)
        await store.note_session_mode("assistant", moded.runtime_session_id, "plan")

        await cmd_list(settings, store, argparse.Namespace(agent=None))
    finally:
        await store.close()
    said = {line.split()[2]: line.split()[-1] for line in capsys.readouterr().out.splitlines()}
    assert said == {
        "files": "memory=yes", "noted": "memory=yes", "bare": "memory=no", "emptied": "memory=no", "stored": "memory=yes",
        "moded": "memory=no",
    }


async def test_deleting_a_conversation_by_hand_takes_its_manifest_too(tmp_path: Path, capsys) -> None:
    import argparse

    from crucible.sessions_cli import cmd_delete
    from crucible.tool_manifests import session_manifest_path

    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        data_dir=str(tmp_path / "data"),
    )
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        manifest = session_manifest_path(tmp_path / "data" / "tool-manifests", "assistant", record.runtime_session_id)
        manifest.parent.mkdir(parents=True)
        manifest.write_text("[]")
        memory = settings.resolved_session_dir / "assistant" / record.runtime_session_id / f"1_{record.runtime_session_id}.jsonl"
        memory.parent.mkdir(parents=True)
        memory.write_text("{}")
        files = AttachmentStore(settings.resolved_attachments_dir, max_bytes=1024)
        (attachment,) = await files.save_many("assistant", "dm1", [IncomingFile("a.pdf", b"a", "application/pdf", key="f1")])
        # An agent that keeps one conversation per asking conversation keeps one for this: it goes too — the
        # same agent's conversation for another of the asker's does not.
        from crucible.ports.delegation import per_conversation_key

        asked_key = per_conversation_key("assistant", "dm1")
        asked, _ = await store.get_or_create("jira", asked_key, asked_key, KIND_DM)
        (asked_file,) = await files.save_many("jira", asked_key, [IncomingFile("b.txt", b"b", "text/plain", key="f2")])
        other_key = per_conversation_key("assistant", "dm2")
        await store.get_or_create("jira", other_key, other_key, KIND_DM)

        await cmd_delete(settings, store, argparse.Namespace(agent="assistant", conversation_id="dm1"))

        assert not manifest.exists() and not memory.parent.exists()
        assert not Path(attachment.path).exists()  # the files it received went with it
        assert not Path(asked_file.path).exists()
        assert {r.conversation_id for r in await store.list("jira")} == {other_key}
        out = capsys.readouterr().out
        assert "deleted assistant/dm1 (memory: forgotten," in out and "deleted jira's conversation for it" in out
        # purge-idle by hand takes the files of what it forgets, the same way.
        from crucible.sessions_cli import cmd_purge_idle

        idle, _ = await store.get_or_create("assistant", "idle", "idle", KIND_DM)
        long_ago = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        await run_sql(store, "UPDATE sessions SET last_active = ? WHERE conversation_id = ?", (long_ago, "idle"),
        )
        (kept_until_idle,) = await files.save_many("assistant", "idle", [IncomingFile("b.pdf", b"b", "application/pdf", key="f2")])
        await cmd_purge_idle(settings, store, argparse.Namespace(days=30, agent=None))
        assert not Path(kept_until_idle.path).exists()
        assert "purged 1 session(s)" in capsys.readouterr().out
    finally:
        await store.close()


def test_memory_kept_under_the_former_name_moves_once_and_is_left_alone_beside_a_new_directory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    former, current = tmp_path / "pi-sessions", tmp_path / "sessions"
    (former / "assistant" / "assistant--T1").mkdir(parents=True)
    (former / "assistant" / "assistant--T1" / "memory.jsonl").write_text("{}", encoding="utf-8")

    assert move_memory_root(former, current) is True
    assert (current / "assistant" / "assistant--T1" / "memory.jsonl").is_file() and not former.exists()
    assert move_memory_root(former, current) is False  # a second replica: nothing left to move
    assert move_memory_root(None, current) is False  # the operator names the directory

    (former / "assistant").mkdir(parents=True)  # both present: somebody put memory in the new place already
    with caplog.at_level(logging.WARNING):
        assert move_memory_root(former, current) is False
    assert former.is_dir() and "not read any more" in caplog.text


async def test_startup_moves_the_former_directory_before_arranging_what_is_in_it(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        dotenv_path="/dev/null", data_dir=str(tmp_path), store_backend="sqlite",
    )
    former = tmp_path / "pi-sessions" / "assistant"
    former.mkdir(parents=True)
    flat = "2026-01-01T00-00-00-000Z_assistant--T1.jsonl"  # the side-by-side layout of old
    (former / flat).write_text("{}", encoding="utf-8")
    store = SqlStore(sqlite_url(str(tmp_path / "s.db")))
    try:
        await prepare_runtime_storage(settings, store)
    finally:
        await store.close()
    assert (tmp_path / "sessions" / "assistant" / "assistant--T1" / flat).is_file()
    assert not (tmp_path / "pi-sessions").exists()


async def test_memory_is_forgotten_through_the_runtime_when_the_application_says_how(tmp_path: Path, capsys) -> None:
    """A runtime that keeps a conversation elsewhere than in files — a session
    on the adapter's side — is asked to forget it: by the sweep, by the startup
    housekeeping and by a hand's delete alike; the files are then not its."""
    import argparse

    from crucible.sessions_cli import cmd_delete, cmd_purge_idle

    forgotten: list[tuple[str, str]] = []

    async def forget(agent: str, runtime_session_id: str) -> None:
        forgotten.append((agent, runtime_session_id))

    settings = Settings(_env_file=None, data_dir=str(tmp_path / "data"))  # pyright: ignore[reportCallIssue]
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        memory = settings.resolved_session_dir / "assistant" / record.runtime_session_id / "kept.jsonl"
        memory.parent.mkdir(parents=True)
        memory.write_text("{}")
        await cmd_delete(settings, store, argparse.Namespace(agent="assistant", conversation_id="dm1"), forget=forget)
        assert forgotten == [("assistant", record.runtime_session_id)] and memory.exists()
        # What there was is said whichever way it went: the runtime was asked to forget memory kept here.
        assert "(memory: forgotten," in capsys.readouterr().out
        bare, _ = await store.get_or_create("assistant", "bare", "bare", KIND_DM)
        await cmd_delete(settings, store, argparse.Namespace(agent="assistant", conversation_id="bare"), forget=forget)
        assert forgotten[-1] == ("assistant", bare.runtime_session_id)
        assert "(memory: none kept," in capsys.readouterr().out

        idle, _ = await store.get_or_create("assistant", "idle", "idle", KIND_DM)
        long_ago = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        await run_sql(store, "UPDATE sessions SET last_active = ? WHERE conversation_id = ?", (long_ago, "idle"),
        )
        await cmd_purge_idle(settings, store, argparse.Namespace(days=30, agent=None), forget=forget)
        assert forgotten[-1] == ("assistant", idle.runtime_session_id)

        older, _ = await store.get_or_create("assistant", "older", "older", KIND_DM)
        await run_sql(store, "UPDATE sessions SET last_active = ? WHERE conversation_id = ?", (long_ago, "older"),
        )
        await prepare_runtime_storage(settings.model_copy(update={"session_retention_days": 30}), store, forget=forget)
        assert forgotten[-1] == ("assistant", older.runtime_session_id) and await store.list("assistant") == []
    finally:
        await store.close()


async def test_a_conversation_whose_memory_cannot_be_forgotten_keeps_its_record_for_the_next_purge(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """Memory kept where the runtime does not answer now (an agent's own
    container, down): the record stays, or the memory would be nobody's, and
    the rest are forgotten all the same. The agent is asked once a purge —
    its other conversations wait with it rather than each wait as long."""
    from crucible.sessions_cli import cmd_delete

    down = {"remote"}
    forgotten: list[str] = []
    asked: list[str] = []

    async def forget(agent: str, runtime_session_id: str) -> None:
        asked.append(agent)
        if agent in down:
            raise RuntimeError(f"{agent}'s runtime host is not reachable")
        forgotten.append(runtime_session_id)

    settings = Settings(_env_file=None, data_dir=str(tmp_path / "data"))  # pyright: ignore[reportCallIssue]
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        long_ago = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
        for agent, conversation in (("remote", "old"), ("remote", "older"), ("assistant", "old")):
            await store.get_or_create(agent, conversation, conversation, KIND_DM)
        await run_sql(store, "UPDATE sessions SET last_active = ?", (long_ago,))
        with caplog.at_level(logging.WARNING):
            gone = await purge_idle(settings.resolved_session_dir, store, days=30, forget=forget)
        assert [r.agent for r in gone] == ["assistant"] and len(forgotten) == 1
        assert sorted(asked) == ["assistant", "remote"]
        assert sorted(r.agent for r in await store.list()) == ["remote", "remote"]
        assert "conversations of remote are kept" in caplog.text and "not reachable" in caplog.text
        # By hand, the same: said, the row kept, the command failed.
        assert await cmd_delete(settings, store, argparse.Namespace(agent="remote", conversation_id="old"), forget=forget) == 1
        assert sorted(r.agent for r in await store.list()) == ["remote", "remote"]
        down.clear()
        assert await purge_idle(settings.resolved_session_dir, store, days=30, forget=forget) != []
        assert await store.list() == []
    finally:
        await store.close()


async def test_memory_kept_out_of_reach_is_listed_and_forgotten_as_its_keeper_says(tmp_path: Path, capsys) -> None:
    """An agent in a container of its own keeps its memory there: the list
    asks the container once, says unknown when it does not answer, and a
    delete says what there was."""
    from crucible.sessions_cli import cmd_delete, cmd_list

    settings = Settings(_env_file=None, data_dir=str(tmp_path / "data"))  # pyright: ignore[reportCallIssue]
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    asked: list[str] = []
    try:
        kept, _ = await store.get_or_create("remote", "kept", "kept", KIND_DM)
        await store.get_or_create("remote", "bare", "bare", KIND_DM)
        await store.get_or_create("down", "any", "any", KIND_DM)
        await store.get_or_create("assistant", "here", "here", KIND_DM)

        async def kept_elsewhere(agent: str) -> frozenset[str] | None:
            asked.append(agent)
            if agent == "down":
                raise RuntimeError("down's runtime host is not reachable")
            return frozenset({kept.runtime_session_id}) if agent == "remote" else None

        await cmd_list(settings, store, argparse.Namespace(agent=None), kept_elsewhere=kept_elsewhere)
        out, err = capsys.readouterr()
        said = {line.split()[2]: line.split()[-1] for line in out.splitlines()}
        assert said == {"kept": "memory=yes", "bare": "memory=no", "any": "memory=unknown", "here": "memory=no"}
        assert "memory of down's conversations unknown: down's runtime host is not reachable" in err
        assert sorted(asked) == ["assistant", "down", "remote"]  # once per agent

        async def forget(agent: str, runtime_session_id: str) -> None:
            pass

        for conversation, memory in (("kept", "forgotten"), ("bare", "none kept")):
            args = argparse.Namespace(agent="remote", conversation_id=conversation)
            assert await cmd_delete(settings, store, args, forget=forget, kept_elsewhere=kept_elsewhere) == 0
            assert f"(memory: {memory}," in capsys.readouterr().out
    finally:
        await store.close()
