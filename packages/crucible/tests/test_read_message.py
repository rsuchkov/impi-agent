# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""read_message: one message of the turn's own conversation, whole — through
the real runner, the real reader over the session store, and a fake chat."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from crucible.builtin_tools import READ_MESSAGE_MAX_CHARS, ReadMessage
from crucible.interactions.reading import ChatMessageReader
from crucible.ports.chat.gateway import GATEWAY_SLACK
from crucible.ports.chat.types import (
    KIND_CHANNEL,
    KIND_THREAD,
    ConversationRef,
    PostSnippet,
)
from crucible.ports.tool_service import OUTCOME_ERROR, OUTCOME_OK
from crucible.python_runs import RunPython, RunPythonSettings
from crucible.store.base import GatewayAddress
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.chat import FakeChat
from crucible.tools.base import UNTRUSTED_NOTE
from crucible.tools.registry import ToolRegistry
from crucible.tools.runner import ToolRunner

AGENT = "assistant"
WHEN = datetime(2026, 12, 14, 9, 30, tzinfo=timezone.utc)


class _Directory:
    def list_agents(self) -> list:
        return []


class _Presence:
    """The agent's own client on Slack, and nobody else's."""

    def __init__(self, chat: FakeChat) -> None:
        self.chat = chat
        self.asked: list[tuple[str, str]] = []

    def poster(self, agent: str, gateway: str = "") -> FakeChat | None:
        self.asked.append((agent, gateway))
        return self.chat if agent == AGENT and gateway == GATEWAY_SLACK else None

    def sink(self, agent: str) -> None:
        return None


class _FailingChat(FakeChat):
    async def get_post(self, ref: ConversationRef, message_id: str) -> PostSnippet | None:
        raise RuntimeError("ratelimited")


@pytest.fixture
async def store(tmp_path: Path):
    opened = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    yield opened
    await opened.close()


@pytest.fixture
async def closing():
    opened: list[RunPython] = []
    yield opened
    for tool in opened:
        await tool.aclose()


def _runner(store: SqlStore, chat: FakeChat, *, run_python: RunPython | None = None) -> tuple[ToolRunner, _Presence]:
    presence = _Presence(chat)
    tools: tuple[Any, ...] = (ReadMessage(),) + ((run_python,) if run_python is not None else ())
    runner = ToolRunner(
        ToolRegistry(tools), directory=_Directory(), admins={},  # type: ignore[arg-type]
        allowlists={AGENT: frozenset({"read_message", "run_python"})},
        tool_configs={"run_python": RunPythonSettings(_env_file=None)},  # type: ignore[call-arg]
        reader_svc=ChatMessageReader(presence, store),  # type: ignore[arg-type]
    )
    return runner, presence


async def _thread(store: SqlStore) -> str:
    record, _ = await store.get_or_create(AGENT, "C1", "100.1", KIND_THREAD, user_id="U1", gateway=GATEWAY_SLACK)
    return record.runtime_session_id


def _chat() -> FakeChat:
    chat = FakeChat()
    chat.thread_posts["100.1"] = [
        PostSnippet(message_id="100.1", username="roman", text="how do I renew the cert?", timestamp=WHEN),
        PostSnippet(message_id="200.2", username="onyx", text="Hello!\nRenew it in the admin console.", timestamp=WHEN),
    ]
    chat.thread_posts["900.9"] = [PostSnippet(message_id="900.1", username="eve", text="another thread's")]
    chat.recent_posts["C1"] = [PostSnippet(message_id="300.3", username="roman", text="top of the channel")]
    chat.recent_posts["C2"] = [PostSnippet(message_id="500.5", username="eve", text="another channel's")]
    return chat


async def test_it_reads_a_message_of_the_thread_whole_as_a_strangers_text(store: SqlStore) -> None:
    chat = _chat()
    runner, presence = _runner(store, chat)
    answer = await runner.call(AGENT, await _thread(store), "read_message", {"message_id": " 200.2 "})
    assert answer.outcome == OUTCOME_OK and answer.untrusted
    assert answer.result == {"untrusted": True, "note": UNTRUSTED_NOTE, "data": {
        "message_id": "200.2", "author": "onyx", "at": "2026-12-14T09:30:00+00:00",
        "text": "Hello!\nRenew it in the admin console.",
    }}
    # Asked of the agent's own client on the conversation's gateway, at the thread.
    assert presence.asked == [(AGENT, GATEWAY_SLACK)]
    ref, message_id = chat.post_reads[0]
    assert (ref.channel_id, ref.thread_root_id, message_id) == ("C1", "100.1", "200.2")


async def test_a_message_of_another_thread_or_channel_is_not_found(store: SqlStore) -> None:
    runner, _ = _runner(store, _chat())
    session = await _thread(store)
    for message_id in ("900.1", "300.3", "nope"):
        answer = await runner.call(AGENT, session, "read_message", {"message_id": message_id})
        assert (answer.outcome, answer.error) == (OUTCOME_ERROR, f"no message {message_id} in this conversation")


async def test_a_channel_conversation_reads_its_channel(store: SqlStore) -> None:
    runner, _ = _runner(store, _chat())
    record, _ = await store.get_or_create(AGENT, "C1", "C1", KIND_CHANNEL, user_id="U1", gateway=GATEWAY_SLACK)
    answer = await runner.call(AGENT, record.runtime_session_id, "read_message", {"message_id": "300.3"})
    assert answer.outcome == OUTCOME_OK and answer.result["data"]["text"] == "top of the channel"
    assert answer.result["data"]["at"] == ""  # no time known, none said
    other = await runner.call(AGENT, record.runtime_session_id, "read_message", {"message_id": "500.5"})
    assert other.error == "no message 500.5 in this conversation"


async def test_it_reads_where_the_conversation_is_on_its_gateway(store: SqlStore) -> None:
    # A conversation keyed across gateways: the platform's own ids on Slack.
    chat = _chat()
    runner, _ = _runner(store, chat)
    session = await _thread(store)
    await store.set_gateway_address(AGENT, "100.1", GATEWAY_SLACK, GatewayAddress("C7", "700.1", KIND_THREAD))
    await runner.call(AGENT, session, "read_message", {"message_id": "700.2"})
    ref, _ = chat.post_reads[0]
    assert (ref.channel_id, ref.thread_root_id) == ("C7", "700.1")


async def test_a_message_past_the_limit_is_cut_with_a_mark(store: SqlStore) -> None:
    chat = _chat()
    chat.thread_posts["100.1"].append(PostSnippet(message_id="400.4", username="ci", text="l" * (READ_MESSAGE_MAX_CHARS + 10)))
    runner, _ = _runner(store, chat)
    answer = await runner.call(AGENT, await _thread(store), "read_message", {"message_id": "400.4"})
    text = answer.result["data"]["text"]
    assert text == "l" * READ_MESSAGE_MAX_CHARS + " [… 10 more characters not shown]"


async def test_an_unresolved_conversation_and_a_failing_platform_are_said_in_words(store: SqlStore) -> None:
    runner, _ = _runner(store, _chat())
    unknown = await runner.call(AGENT, "assistant--nobody", "read_message", {"message_id": "200.2"})
    assert unknown.outcome == OUTCOME_ERROR and "could not be resolved" in unknown.error
    runner, _ = _runner(store, _FailingChat())
    failed = await runner.call(AGENT, await _thread(store), "read_message", {"message_id": "200.2"})
    assert failed.outcome == OUTCOME_ERROR and failed.error == "the chat platform would not give message 200.2: ratelimited"
    missing = await runner.call(AGENT, await _thread(store), "read_message", {})
    assert missing.outcome == OUTCOME_ERROR and "message_id" in missing.error


async def test_a_program_may_read_messages(store: SqlStore, closing) -> None:
    run_python = RunPython()
    closing.append(run_python)
    runner, _ = _runner(store, _chat(), run_python=run_python)
    answer = await runner.call(AGENT, await _thread(store), "run_python", {"code": (
        "rs = await call_many('read_message', [{'message_id': i} for i in ['100.1', '200.2']])\n"
        "[r['ok']['author'] for r in rs]"
    )})
    assert answer.outcome == OUTCOME_OK and answer.untrusted  # what it read was strangers'
    assert answer.result["data"]["result"] == ["roman", "onyx"]


def test_it_reads_and_says_so() -> None:
    assert ReadMessage.read_only and ReadMessage.returns_untrusted and not ReadMessage.destructive
    assert ReadMessage.requires == frozenset()
