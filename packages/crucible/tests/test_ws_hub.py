# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""WsHub over real websockets on a local port (offline, aiohttp client)."""

import base64
from pathlib import Path

import aiohttp

from crucible.attachments import AttachmentStore
from crucible.gateways.ws.client import WsChatClient
from crucible.gateways.ws.hub import WsHub
from crucible.ports.chat.directory import AgentInfo
from crucible.ports.chat.flow import TurnStop
from crucible.ports.chat.types import ConversationRef, OutgoingFile
from crucible.testing.waiting import wait_until


class FakeSink:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit(self, msg, chat) -> None:
        self.submitted.append((msg, chat))


class FakeDirectory:
    def agent_user_ids(self):
        return frozenset()

    def list_agents(self):
        return [
            AgentInfo("helper", "helps", "a helper", "ws-helper", "ws:helper"),
            AgentInfo("scribe", "writes", "a scribe", "ws-scribe", "ws:scribe"),
        ]


def _hub(services: dict) -> WsHub:
    return WsHub("127.0.0.1", 0, services, directory=FakeDirectory())


async def _connect(session: aiohttp.ClientSession, port: int, token: str):
    return await session.ws_connect(
        f"http://127.0.0.1:{port}/ws", headers={"Authorization": f"Bearer {token}"}
    )


async def test_rejects_unknown_token() -> None:
    hub = _hub({"probe": ("good-token", None)})
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            try:
                await _connect(session, hub.port, "bad-token")
                raise AssertionError("expected WSServerHandshakeError")
            except aiohttp.WSServerHandshakeError as exc:
                assert exc.status == 401
    finally:
        await hub.stop()


async def test_message_frame_reaches_the_agent_sink_namespaced() -> None:
    hub = _hub({"probe": ("tok", None)})
    sink = FakeSink()
    chat = WsChatClient(hub, "helper")
    hub.register_agent("helper", sink, chat)
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            await ws.send_json({
                "type": "message", "agent": "helper",
                "conversation_id": "user-1", "text": "hi",
            })
            await wait_until(lambda: sink.submitted)
            msg, got_chat = sink.submitted[0]
            assert msg.conversation_id == "probe:user-1"
            assert got_chat is chat
            await ws.close()
    finally:
        await hub.stop()


async def test_allowlist_blocks_foreign_agent_with_error_frame() -> None:
    hub = _hub({"probe": ("tok", ("scribe",))})
    sink = FakeSink()
    hub.register_agent("helper", sink, WsChatClient(hub, "helper"))
    hub.register_agent("scribe", FakeSink(), WsChatClient(hub, "scribe"))
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            await ws.send_json({
                "type": "message", "agent": "helper",
                "conversation_id": "c", "text": "hi",
            })
            frame = await ws.receive_json(timeout=2)
            assert frame["type"] == "error" and "helper" in frame["detail"]
            assert sink.submitted == []
            await ws.close()
    finally:
        await hub.stop()


async def test_agents_discovery_lists_only_allowed_registered_agents() -> None:
    hub = _hub({"probe": ("tok", ("helper",))})
    hub.register_agent("helper", FakeSink(), WsChatClient(hub, "helper"))
    hub.register_agent("scribe", FakeSink(), WsChatClient(hub, "scribe"))
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            await ws.send_json({"type": "agents"})
            frame = await ws.receive_json(timeout=2)
            assert frame["type"] == "agents"
            assert frame["agents"] == [
                {"name": "helper", "role": "helps", "description": "a helper"}
            ]
            await ws.close()
    finally:
        await hub.stop()


async def test_reply_routes_to_the_owning_service_and_strips_namespace() -> None:
    # Two services, same agent, SAME client conversation id: replies must reach
    # each service's own socket with its own (un-namespaced) conversation id.
    hub = _hub({"one": ("tok-1", None), "two": ("tok-2", None)})
    chat = WsChatClient(hub, "helper")
    hub.register_agent("helper", FakeSink(), chat)
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws1 = await _connect(session, hub.port, "tok-1")
            ws2 = await _connect(session, hub.port, "tok-2")
            ref1 = ConversationRef("one:user-7", "one:user-7", "m")
            ref2 = ConversationRef("two:user-7", "two:user-7", "m")
            await chat.post_reply(ref1, "for one")
            await chat.post_notice(ref2, "for two", code="timeout")
            await chat.post_notice(ref2, "plain")
            frame1 = await ws1.receive_json(timeout=2)
            frame2 = await ws2.receive_json(timeout=2)
            frame3 = await ws2.receive_json(timeout=2)
            assert frame1 == {
                "type": "reply", "agent": "helper",
                "conversation_id": "user-7", "text": "for one",
            }
            assert frame2 == {
                "type": "notice", "agent": "helper",
                "conversation_id": "user-7", "text": "for two", "code": "timeout",
            }
            assert "code" not in frame3  # a notice with no kind carries no key
            await ws1.close()
            await ws2.close()
    finally:
        await hub.stop()


async def test_offline_replies_buffer_and_flush_on_reconnect() -> None:
    hub = _hub({"probe": ("tok", None)})
    chat = WsChatClient(hub, "helper")
    hub.register_agent("helper", FakeSink(), chat)
    await hub.start()
    try:
        ref = ConversationRef("probe:u1", "probe:u1", "m")
        await chat.post_reply(ref, "answer while offline")  # no connection yet
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            frame = await ws.receive_json(timeout=2)
            assert frame["text"] == "answer while offline"
            assert frame["conversation_id"] == "u1"
            await ws.close()
    finally:
        await hub.stop()


async def test_new_connection_supersedes_the_old_one() -> None:
    hub = _hub({"probe": ("tok", None)})
    chat = WsChatClient(hub, "helper")
    hub.register_agent("helper", FakeSink(), chat)
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws_old = await _connect(session, hub.port, "tok")
            ws_new = await _connect(session, hub.port, "tok")
            # The old socket is closed by the hub; the new one gets traffic.
            closed = await ws_old.receive(timeout=2)
            assert closed.type in (
                aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED
            )
            await chat.post_reply(ConversationRef("probe:u", "probe:u", "m"), "hi")
            frame = await ws_new.receive_json(timeout=2)
            assert frame["text"] == "hi"
            await ws_new.close()
    finally:
        await hub.stop()


async def test_garbage_and_unknown_frames_answer_error_but_keep_the_socket() -> None:
    hub = _hub({"probe": ("tok", None)})
    sink = FakeSink()
    hub.register_agent("helper", sink, WsChatClient(hub, "helper"))
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            await ws.send_str("{not json")
            assert (await ws.receive_json(timeout=2))["type"] == "error"
            await ws.send_json({"type": "telepathy"})
            assert (await ws.receive_json(timeout=2))["type"] == "error"
            await ws.send_json({"type": "message", "agent": "helper", "text": "no conv"})
            assert (await ws.receive_json(timeout=2))["type"] == "error"
            # The socket survived all three — a valid frame still works.
            await ws.send_json({
                "type": "message", "agent": "helper",
                "conversation_id": "c", "text": "ok",
            })
            await wait_until(lambda: sink.submitted)
            await ws.close()
    finally:
        await hub.stop()


async def test_inline_files_are_stored_and_travel_with_the_message(tmp_path) -> None:
    store = AttachmentStore(tmp_path, max_bytes=1024)
    hub = WsHub(
        "127.0.0.1", 0, {"probe": ("tok", None)},
        directory=FakeDirectory(), attachments=store,
    )
    sink = FakeSink()
    hub.register_agent("helper", sink, WsChatClient(hub, "helper"))
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            await ws.send_json({
                "type": "message", "agent": "helper", "conversation_id": "user-1",
                "text": "",
                "files": [{"name": "photo.jpg", "mime": "image/jpeg",
                           "data": base64.b64encode(b"JPEGDATA").decode()}],
            })
            await wait_until(lambda: sink.submitted)
            msg, _ = sink.submitted[0]
            (attachment,) = msg.attachments
            assert attachment.mime == "image/jpeg"
            assert Path(attachment.path).read_bytes() == b"JPEGDATA"
            await ws.close()
    finally:
        await hub.stop()


async def test_undecodable_file_answers_error_and_never_reaches_the_agent(tmp_path) -> None:
    store = AttachmentStore(tmp_path, max_bytes=1024)
    hub = WsHub(
        "127.0.0.1", 0, {"probe": ("tok", None)},
        directory=FakeDirectory(), attachments=store,
    )
    sink = FakeSink()
    hub.register_agent("helper", sink, WsChatClient(hub, "helper"))
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            await ws.send_json({
                "type": "message", "agent": "helper", "conversation_id": "user-1",
                "text": "look", "files": [{"name": "a.png", "data": "not base64!"}],
            })
            frame = await ws.receive_json(timeout=2)
            assert frame["type"] == "error" and "base64" in frame["detail"]
            assert sink.submitted == []
            await ws.close()
    finally:
        await hub.stop()


async def test_a_sent_file_reaches_the_service_as_a_file_frame() -> None:
    hub = _hub({"probe": ("tok", None)})
    chat = WsChatClient(hub, "helper")
    hub.register_agent("helper", FakeSink(), chat)
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            ref = ConversationRef(
                channel_id="probe:user-1", conversation_id="probe:user-1",
                message_id="m1", thread_root_id="",
            )

            await chat.post_files(
                ref,
                [OutgoingFile(name="chart.png", data=b"PNG", mime="image/png")],
                text="the trend",
            )

            frame = await ws.receive_json(timeout=2)
            assert frame == {
                "type": "file", "agent": "helper", "conversation_id": "user-1",
                "name": "chart.png", "mime": "image/png",
                "data": base64.b64encode(b"PNG").decode(), "text": "the trend",
            }
            await ws.close()
    finally:
        await hub.stop()


async def test_a_file_sent_while_offline_is_buffered_like_a_reply() -> None:
    hub = _hub({"probe": ("tok", None)})
    chat = WsChatClient(hub, "helper")
    hub.register_agent("helper", FakeSink(), chat)
    await hub.start()
    try:
        ref = ConversationRef(
            channel_id="probe:user-1", conversation_id="probe:user-1",
            message_id="m1", thread_root_id="",
        )
        await chat.post_files(ref, [OutgoingFile(name="a.txt", data=b"x")])

        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            frame = await ws.receive_json(timeout=2)
            assert frame["type"] == "file" and frame["name"] == "a.txt"
            await ws.close()
    finally:
        await hub.stop()


async def test_a_token_that_is_not_ascii_is_refused_not_crashed() -> None:
    """The header is whatever the caller put there; the comparison must answer
    401 to it, not 500 — a crash on a byte is a way to tell tokens apart."""
    hub = _hub({"probe": ("good-token", None)})
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            try:
                await session.ws_connect(
                    f"http://127.0.0.1:{hub.port}/ws",
                    headers={"Authorization": "Bearer " + "тайна".encode().decode("latin-1")},  # Non-ASCII on purpose
                )
                raise AssertionError("expected WSServerHandshakeError")
            except aiohttp.WSServerHandshakeError as exc:
                assert exc.status == 401
    finally:
        await hub.stop()


async def test_a_ws_file_is_saved_under_the_conversation_as_the_application_keys_it(tmp_path) -> None:
    class _TaskKey:
        def key(self, agent: str, msg) -> str:
            return "task-7"

        def one_persons(self, agent, msg) -> bool:
            return msg.direct

    store = AttachmentStore(tmp_path, max_bytes=1024)
    hub = WsHub(
        "127.0.0.1", 0, {"probe": ("tok", None)},
        directory=FakeDirectory(), attachments=store, keying=_TaskKey(),
    )
    sink = FakeSink()
    hub.register_agent("helper", sink, WsChatClient(hub, "helper"))
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            await ws.send_json({
                "type": "message", "agent": "helper", "conversation_id": "user-1", "text": "",
                "files": [{"name": "photo.jpg", "mime": "image/jpeg", "data": base64.b64encode(b"JPEGDATA").decode()}],
            })
            await wait_until(lambda: sink.submitted)
            msg, _ = sink.submitted[0]
            assert Path(msg.attachments[0].path).parent == store.conversation_dir("helper", "task-7")
            await ws.close()
    finally:
        await hub.stop()


async def test_a_cancel_frame_stops_the_conversations_turn_and_says_whether_one_ran() -> None:
    class StoppableSink(FakeSink):
        def __init__(self) -> None:
            super().__init__()
            self.stopped: list[str] = []

        async def stop(self, conversation_id: str, *, gateway: str = "", user_id: str = "") -> TurnStop:
            self.stopped.append(conversation_id)
            return TurnStop.STOPPED if len(self.stopped) == 1 else TurnStop.NOTHING_RUNNING  # the first time something ran

    hub = _hub({"probe": ("tok", None)})
    sink = StoppableSink()
    hub.register_agent("helper", sink, WsChatClient(hub, "helper"))
    hub.register_agent("scribe", FakeSink(), WsChatClient(hub, "scribe"))  # cannot stop
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok")
            await ws.send_json({"type": "cancel", "agent": "helper", "conversation_id": "user-1"})
            assert await ws.receive_json() == {"type": "cancelled", "agent": "helper", "conversation_id": "user-1", "cancelled": True}
            assert sink.stopped == ["probe:user-1"]  # the key the flow uses, namespaced like a message
            await ws.send_json({"type": "cancel", "agent": "helper", "conversation_id": "user-1"})
            assert (await ws.receive_json())["cancelled"] is False
            await ws.send_json({"type": "cancel", "agent": "scribe", "conversation_id": "user-1"})
            assert "cannot be stopped" in (await ws.receive_json())["detail"]
            await ws.send_json({"type": "cancel", "agent": "helper"})
            assert "conversation_id" in (await ws.receive_json())["detail"]
            assert sink.submitted == []
            await ws.close()
    finally:
        await hub.stop()


async def test_a_private_notice_is_a_notice_frame_with_its_link_and_the_person_it_is_for() -> None:
    # A service's frames reach that service alone, but a conversation there
    # may be a room: the person it is for rides in the frame, the link beside the text.
    hub = _hub({"one": ("tok-1", None)})
    chat = WsChatClient(hub, "helper")
    hub.register_agent("helper", FakeSink(), chat)
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session:
            ws = await _connect(session, hub.port, "tok-1")
            ref = ConversationRef("one:user-7", "one:user-7", "m")
            await chat.whisper_notice(ref, "user-7", "Sign in first.", code="not_admitted", link="https://idp.example/s", label="Sign in")
            await chat.whisper_notice(ref, "user-7", "Not now.", code="not_admitted")
            assert await ws.receive_json(timeout=2) == {
                "type": "notice", "agent": "helper", "conversation_id": "user-7", "text": "Sign in first.",
                "code": "not_admitted", "link": "https://idp.example/s", "label": "Sign in", "for_user_id": "user-7",
            }
            frame = await ws.receive_json(timeout=2)
            assert "link" not in frame and "label" not in frame and frame["for_user_id"] == "user-7"
            await chat.post_notice(ref, "Timed out.", code="timeout")
            assert "for_user_id" not in await ws.receive_json(timeout=2)  # everyone's
            await ws.close()
    finally:
        await hub.stop()
