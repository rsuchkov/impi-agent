# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Slash commands over the HTTP receiver: /command/{agent} → a private turn."""

import logging
from pathlib import Path

import aiohttp
import pytest

from crucible.gateways.mattermost import MattermostCallbackCodec
from crucible.gateways.mattermost.callbacks import _direct_with
from crucible.interactions import (
    InteractionDispatcher,
    InteractionsServer,
    MappingPresence,
)
from crucible.interactions.pending_ui import PendingUiRequests
from crucible.interactions.screens import DIRECT_ONLY_TEXT, ScreenRegistry, View
from crucible.ports.chat.types import KIND_CHANNEL, KIND_DM, KIND_THREAD
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.chat import FakeChat
from crucible.testing.presence import presence_of

# A real Mattermost payload (captured from a live server with a slash command
# invoked inside a thread); the engine parses exactly this shape.
THREAD_PAYLOAD = {
    "channel_id": "15wipcrtgfdq9ky7koz98oo4kh",
    "channel_name": "duo-54836",
    "command": "/summarize",
    "response_url": "http://localhost:8065/hooks/commands/qikjnio1x7ftjb34qefiws7owe",
    "root_id": "4d97wbwit3fnpm39jm7ex45pjr",
    "team_domain": "test",
    "team_id": "ww3d9nsmijdstmjz8yiz3czhch",
    "text": "коротко",
    "token": "good-token",
    "trigger_id": "NG14emdiNGdodHI1OGo5",
    "user_id": "hub1dray3jypdr34ctydssqr5c",
    "user_name": "r42x",
}


BOTS = {"assistant": "bot5y3tcbfyb8xgk8nqkgcyhr", "other": "otherbot9n4ftmzq1krdh5x8c7w"}


class SinkSpy:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit(self, msg, chat) -> None:
        self.submitted.append(msg)


async def _server(
    store, *, tokens=("good-token",), token_owners=("assistant",),
    agents=None, default_agent="", present="assistant", screens=None, chat=None,
    agent_user_id=lambda agent: BOTS.get(agent, ""),
) -> tuple[InteractionsServer, SinkSpy]:
    spy = SinkSpy()
    dispatcher = InteractionDispatcher(
        store,
        presence_of(chat or object(), sink=spy, agent=present),  # type: ignore[arg-type]
        PendingUiRequests(), store, screens=screens,
    )
    server = InteractionsServer(
        dispatcher, MattermostCallbackCodec(), MappingPresence({}),
        host="127.0.0.1", port=0,
        command_tokens=lambda agent: tuple(tokens) if agent in token_owners else (),
        agents=(lambda: tuple(agents)) if agents is not None else None,
        default_agent=default_agent,
        agent_user_id=agent_user_id,
    )
    await server.start()
    return server, spy


async def _post(port: int, agent: str, payload: dict) -> tuple[int, dict]:
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"http://127.0.0.1:{port}/command/{agent}", data=payload
        ) as resp:
            body = await resp.json()
            return resp.status, body


async def test_command_in_a_thread_starts_a_private_turn(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store)
    try:
        status, body = await _post(server.port, "assistant", THREAD_PAYLOAD)
        assert status == 200
        assert body["response_type"] == "ephemeral"  # the receipt is private too
        msg = spy.submitted[0]
        assert msg.conversation_id == THREAD_PAYLOAD["root_id"]  # the thread, not the channel
        assert msg.channel_id == THREAD_PAYLOAD["channel_id"]
        assert msg.kind == KIND_THREAD and msg.ref.thread_root_id == THREAD_PAYLOAD["root_id"]
        assert msg.text == "/summarize коротко"  # trigger + args
        assert msg.user_id == THREAD_PAYLOAD["user_id"] and msg.username == "r42x"
        assert msg.synthetic is True and msg.mentioned is True
        assert msg.gateway == "mattermost"  # the receiver's gateway: what the conversation is entitled to depends on it
    finally:
        await server.stop()
        await store.close()


async def test_command_outside_a_thread_runs_as_the_channel(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store)
    try:
        await _post(server.port, "assistant", {**THREAD_PAYLOAD, "root_id": ""})
        msg = spy.submitted[0]
        assert msg.conversation_id == THREAD_PAYLOAD["channel_id"]
        assert msg.kind == KIND_CHANNEL and msg.ref.thread_root_id == ""
    finally:
        await server.stop()
        await store.close()


async def test_a_direct_message_command_may_name_the_thread_its_answer_goes_to(tmp_path: Path) -> None:
    # A reaction or shortcut on a top-level DM message with DM_REPLIES=thread:
    # the conversation is the DM, the answer goes under that message.
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    spy = SinkSpy()
    dispatcher = InteractionDispatcher(
        store, presence_of(object(), sink=spy, agent="assistant"), PendingUiRequests(), store,  # type: ignore[arg-type]
    )
    try:
        dispatcher.invoke_command(
            "assistant", channel_id="dm1", conversation_id="dm1", kind=KIND_DM, text="/summarize",
            user_id="u1", gateway="mattermost", thread_root_id="p1",
        )
        msg = spy.submitted[0]
        assert msg.conversation_id == "dm1" and msg.kind == KIND_DM
        assert msg.ref.thread_root_id == "p1"
        dispatcher.invoke_command(
            "assistant", channel_id="dm1", conversation_id="dm1", kind=KIND_DM, text="/summarize", user_id="u1",
        )
        assert spy.submitted[1].ref.thread_root_id == ""  # answered at the top when nobody names a thread
    finally:
        await store.close()


async def test_wrong_token_is_refused(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store)
    try:
        status, _ = await _post(server.port, "assistant", {**THREAD_PAYLOAD, "token": "stolen"})
        assert status == 403
        assert spy.submitted == []  # nothing reached the agent
    finally:
        await server.stop()
        await store.close()


async def test_agent_without_configured_commands_is_refused(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store)
    try:
        # 'other' has no configured tokens at all -> commands are off for it.
        status, _ = await _post(server.port, "other", THREAD_PAYLOAD)
        assert status == 403
        assert spy.submitted == []
    finally:
        await server.stop()
        await store.close()


async def test_unknown_agent_answers_unavailable(tmp_path: Path) -> None:
    # Configured, but no live presence (the agent isn't running).
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    spy = SinkSpy()
    dispatcher = InteractionDispatcher(
        store, MappingPresence({}), PendingUiRequests(), store  # nobody is present
    )
    server = InteractionsServer(
        dispatcher, MattermostCallbackCodec(), MappingPresence({}),
        host="127.0.0.1", port=0, command_tokens=lambda agent: ("good-token",),
    )
    await server.start()
    try:
        status, body = await _post(server.port, "assistant", THREAD_PAYLOAD)
        assert status == 200
        assert "unavailable" in body["text"].lower()
        assert spy.submitted == []
    finally:
        await server.stop()
        await store.close()


async def test_repeat_invocations_are_distinct_turns(tmp_path: Path) -> None:
    # The flow dedups on message_id, so two invocations must not collide.
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store)
    try:
        await _post(server.port, "assistant", THREAD_PAYLOAD)
        await _post(server.port, "assistant", THREAD_PAYLOAD)
        ids = [m.ref.message_id for m in spy.submitted]
        assert len(ids) == 2 and ids[0] != ids[1]
        assert all(i.startswith("cmd-") for i in ids)
    finally:
        await server.stop()
        await store.close()


async def test_default_reaches_the_only_agent_there_is(tmp_path: Path) -> None:
    # A single-agent deployment should not have to spell its agent's name in the
    # URL it registers with the platform.
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store, agents=("assistant",))
    try:
        status, _ = await _post(server.port, "default", THREAD_PAYLOAD)

        assert status == 200
        assert spy.submitted[0].text == "/summarize коротко"
    finally:
        await server.stop()
        await store.close()


async def test_default_follows_agent_name_when_several_agents_run(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(
        store, agents=("support", "assistant"), default_agent="assistant",
    )
    try:
        status, _ = await _post(server.port, "default", THREAD_PAYLOAD)

        assert status == 200  # resolved to assistant, whose token this is
        assert spy.submitted
    finally:
        await server.stop()
        await store.close()


async def test_default_with_no_agent_to_resolve_to_is_refused(tmp_path: Path) -> None:
    # Several agents and none of them named as the default: guessing an owner
    # would run someone's command as the wrong bot.
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(
        store, agents=("support", "assistant"), default_agent="ghost",
    )
    try:
        status, _ = await _post(server.port, "default", THREAD_PAYLOAD)

        assert status == 404
        assert spy.submitted == []
    finally:
        await server.stop()
        await store.close()


async def test_an_agent_really_called_default_keeps_its_own_endpoint(tmp_path: Path) -> None:
    # The reserved word must not change what an existing registration means.
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(
        store, token_owners=("default",), present="default",
        agents=("default", "assistant"), default_agent="assistant",
    )
    try:
        status, _ = await _post(server.port, "default", THREAD_PAYLOAD)

        assert status == 200  # the token checked was the real agent's, not assistant's
        assert spy.submitted
    finally:
        await server.stop()
        await store.close()


async def test_default_still_has_to_prove_the_token(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store, agents=("assistant",))
    try:
        status, _ = await _post(server.port, "default", {**THREAD_PAYLOAD, "token": "stolen"})

        assert status == 403
        assert spy.submitted == []
    finally:
        await server.stop()
        await store.close()


# --- a direct message --------------------------------------------------------------


USER = THREAD_PAYLOAD["user_id"]
DIRECT = {**THREAD_PAYLOAD, "root_id": "", "channel_name": f"{USER}__bot5y3tcbfyb8xgk8nqkgcyhr"}


@pytest.mark.parametrize(("channel_name", "user_id", "other"), [
    ("a1__b2", "a1", "b2"),
    ("a1__b2", "b2", "a1"),  # either side may be the one typing
    ("a1__a1", "a1", "a1"),  # a note to self
    ("a1__b2", "c3", ""),
    ("a1__b2__c3", "a1", ""),
    ("town-square", "a1", ""),
    ("", "", ""),
])
def test_a_direct_message_is_the_channel_named_for_its_two_people(
    channel_name: str, user_id: str, other: str,
) -> None:
    assert _direct_with(channel_name, user_id) == other


@pytest.mark.parametrize(("channel_name", "known", "kind"), [
    (f"{USER}__bot5y3tcbfyb8xgk8nqkgcyhr", True, KIND_DM),
    (f"{USER}__someone6else7entirely8here", True, KIND_CHANNEL),  # two people
    (f"{USER}__otherbot9n4ftmzq1krdh5x8c7w", True, KIND_CHANNEL),  # another agent's
    (f"{USER}__bot5y3tcbfyb8xgk8nqkgcyhr", False, KIND_CHANNEL),  # not logged in yet
])
async def test_only_the_agents_own_direct_message_counts_as_one(
    tmp_path: Path, channel_name: str, known: bool, kind: str,
) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store, agent_user_id=lambda agent: BOTS[agent] if known else "")
    try:
        await _post(server.port, "assistant", {**DIRECT, "channel_name": channel_name})
        assert spy.submitted[0].kind == kind
    finally:
        await server.stop()
        await store.close()


async def test_without_a_way_to_know_the_agent_any_direct_message_counts(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store, agent_user_id=None)
    try:
        await _post(server.port, "assistant", {**DIRECT, "channel_name": f"{USER}__someone6else7entirely8here"})
        assert spy.submitted[0].kind == KIND_DM
    finally:
        await server.stop()
        await store.close()


async def test_a_command_in_a_direct_message_runs_as_one(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store)
    try:
        await _post(server.port, "assistant", DIRECT)
        assert spy.submitted[0].kind == KIND_DM
        await _post(server.port, "assistant", {**DIRECT, "root_id": "r1"})
        assert spy.submitted[1].kind == KIND_THREAD  # a thread in it is still a thread
    finally:
        await server.stop()
        await store.close()


class PrivateScreen:
    command = "private"
    direct_only = True

    def __init__(self) -> None:
        self.rendered = 0

    async def render(self, state, *, user_id: str) -> View:
        self.rendered += 1
        return View.of("only yours")


async def test_a_direct_only_screen_opens_in_a_direct_message_and_nowhere_else(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, screen = FakeChat(), PrivateScreen()
    screens = ScreenRegistry()
    screens.register(screen)
    server, spy = await _server(store, screens=screens, chat=chat)
    try:
        for elsewhere in ({**DIRECT, "channel_name": "town-square"}, {**DIRECT, "root_id": "r1"}):
            status, body = await _post(server.port, "assistant", {**elsewhere, "command": "/private"})
            assert status == 200 and body == {"response_type": "ephemeral", "text": DIRECT_ONLY_TEXT}
        assert screen.rendered == 0 and chat.posted_cards == [] and spy.submitted == []

        status, body = await _post(server.port, "assistant", {**DIRECT, "command": "/private"})
        assert status == 200 and body == {} and screen.rendered == 1 and len(chat.posted_cards) == 1
    finally:
        await server.stop()
        await store.close()


# --- a screen that will not appear here -------------------------------------------


class PickyScreen:
    """A screen with an opinion about where it may be opened."""

    command = "picky"

    def __init__(self) -> None:
        self.rendered = 0

    async def admits(self, *, user_id: str, ref) -> str:
        return "" if user_id == "welcome" else "not for you, not here"

    async def render(self, state, *, user_id: str) -> View:
        self.rendered += 1
        return View.of("the contents")


async def test_a_refused_screen_answers_privately_and_posts_nothing(
    tmp_path: Path,
) -> None:
    """The refusal is the command's own answer — ephemeral, in the platform's
    shape for a command rather than for a click — and nothing reaches the
    conversation, which is the point of refusing."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, screen = FakeChat(), PickyScreen()
    screens = ScreenRegistry()
    screens.register(screen)
    server, spy = await _server(store, screens=screens, chat=chat)
    try:
        status, body = await _post(server.port, "assistant", {**THREAD_PAYLOAD, "command": "/picky"})

        assert status == 200
        assert body == {"response_type": "ephemeral", "text": "not for you, not here"}
        assert chat.posted_cards == []  # nothing was drawn into the conversation
        assert screen.rendered == 0  # and nothing was rendered to draw
        assert spy.submitted == []  # nor did it fall through to the agent
    finally:
        await server.stop()
        await store.close()


async def test_an_admitted_screen_is_posted_and_answers_with_nothing(
    tmp_path: Path,
) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, screen = FakeChat(), PickyScreen()
    screens = ScreenRegistry()
    screens.register(screen)
    server, _ = await _server(store, screens=screens, chat=chat)
    try:
        status, body = await _post(
            server.port, "assistant", {**THREAD_PAYLOAD, "command": "/picky", "user_id": "welcome"}
        )

        assert status == 200 and body == {}  # the card IS the answer
        assert screen.rendered == 1
        assert len(chat.posted_cards) == 1
    finally:
        await server.stop()
        await store.close()


async def test_the_log_records_the_command_but_not_its_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """What was typed is the person's: the log keeps that a command ran, for whom
    and how long it was; the text itself only at DEBUG."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, _spy = await _server(store)
    try:
        with caplog.at_level(logging.INFO, logger="crucible.interactions.dispatcher"):
            status, _ = await _post(server.port, "assistant", THREAD_PAYLOAD)
        assert status == 200
        joined = "\n".join(r.getMessage() for r in caplog.records)
        assert "command for assistant" in joined
        assert "коротко" not in joined
    finally:
        await server.stop()
        await store.close()


async def test_the_receivers_answer_to_a_click_says_the_controls_label(tmp_path: Path) -> None:
    from crucible.store.base import InteractionRecord

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server, spy = await _server(store)
    try:
        await store.create_interaction(InteractionRecord(
            interaction_id="i1", token="tok", agent="assistant", channel_id="ch1", conversation_id="root1",
            kind="thread", created_at="2026-01-01T00:00:00+00:00", gateway="mattermost",
        ))
        async with aiohttp.ClientSession() as session:
            async with session.post(f"http://127.0.0.1:{server.port}/interact", json={
                "context": {"token": "tok", "value": "plan-approve:fd01", "id": "approve", "label": "Approve", "data": "fd01"},
                "user_id": "u1", "post_id": "p1",
            }) as resp:
                body = await resp.json()
        assert body["update"]["message"] == "Selected: Approve"  # the label, not the value
        assert spy.submitted[0].click is not None and spy.submitted[0].click.data == "fd01"
    finally:
        await server.stop()
        await store.close()
