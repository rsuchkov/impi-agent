# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The folder a client names for a turn (K174) — the check, and the http
body's ``cwd`` — and the port a server says it was given (port 0)."""

import asyncio
import os
from pathlib import Path

import aiohttp
import pytest

from crucible.gateways.http import HttpChatClient, HttpHub, TokenCallers
from crucible.gateways.working_dir import (
    CWD_NOT_ALLOWED,
    CWD_REFUSED,
    ConversationFolders,
    WorkingDirRefused,
    working_dir_within,
)
from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.chat.types import IncomingMessage
from crucible.tools.server import ToolServer


def test_a_folder_inside_a_root_is_taken_resolved(tmp_path: Path) -> None:
    (tmp_path / "root" / "app").mkdir(parents=True)
    assert working_dir_within(str(tmp_path / "root" / "app" / "."), [str(tmp_path / "root")]) == str(
        (tmp_path / "root" / "app").resolve()
    )


def test_a_conversation_keeps_its_folder_checked_again_and_the_oldest_is_forgotten(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    folders = ConversationFolders(remembered=1)
    assert folders.folder("helper", "c1", None, [str(root)]) == ""
    assert folders.folder("helper", "c1", str(root / "a"), [str(root)]) == str((root / "a").resolve())
    assert folders.folder("helper", "c1", None, [str(root)]) == str((root / "a").resolve())
    # Checked against the roots each time: a root withdrawn refuses it.
    with pytest.raises(WorkingDirRefused):
        folders.folder("helper", "c1", None, [str(root / "b")])
    # Past what is remembered, the least recently named goes.
    folders.folder("helper", "c2", str(root / "b"), [str(root)])
    assert folders.folder("helper", "c1", None, [str(root)]) == ""


@pytest.mark.parametrize("name", ["outside", "root/link", "root/missing", "root/file"])
def test_a_folder_not_inside_a_root_is_refused(tmp_path: Path, name: str) -> None:
    (tmp_path / "root").mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "root" / "file").write_text("x")
    os.symlink(tmp_path / "outside", tmp_path / "root" / "link")
    with pytest.raises(WorkingDirRefused) as refused:
        working_dir_within(str(tmp_path / name), [str(tmp_path / "root")])
    assert refused.value.code == CWD_REFUSED


def test_a_relative_folder_and_no_roots_are_refused(tmp_path: Path) -> None:
    with pytest.raises(WorkingDirRefused) as refused:
        working_dir_within("root", [str(tmp_path)])
    assert refused.value.code == CWD_REFUSED
    with pytest.raises(WorkingDirRefused) as refused:
        working_dir_within(str(tmp_path), [])
    assert refused.value.code == CWD_NOT_ALLOWED


class _Sink:
    def __init__(self) -> None:
        self.submitted: list[IncomingMessage] = []

    def submit(self, msg, chat) -> None:
        self.submit_tracked(msg, chat)

    def submit_tracked(self, msg, chat) -> asyncio.Future:
        self.submitted.append(msg)

        async def reply() -> TurnOutcome:
            await chat.post_reply(msg.ref, "ok")
            return TurnOutcome.REPLIED

        return asyncio.ensure_future(reply())


AUTH = {"Authorization": "Bearer tok", "X-User-Id": "u-7"}
MESSAGES = "/v1/agents/helper/conversations/c1/messages"


async def _turn_over(hub: HttpHub) -> None:
    async def idle() -> None:
        while hub.turns.active_count():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(idle(), 2)


async def test_the_http_body_names_a_folder_within_the_callers_roots(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    (root / "app").mkdir(parents=True)
    sink = _Sink()
    hub = HttpHub(
        "127.0.0.1", 0, TokenCallers({"desk": ("tok", None), "bare": ("tok-bare", None)}, roots={"desk": (str(root),)}),
    )
    hub.register_agent("helper", sink, HttpChatClient(hub.turns, "helper"))
    await hub.start()
    try:
        url = f"http://127.0.0.1:{hub.port}{MESSAGES}"
        async with aiohttp.ClientSession() as s:
            async with s.post(url, json={"clientMessageId": "m0", "text": "x", "cwd": str(tmp_path)}, headers=AUTH) as r:
                assert r.status == 422 and (await r.json())["error"]["code"] == "cwd_refused"
            bare = {**AUTH, "Authorization": "Bearer tok-bare"}
            async with s.post(url, json={"clientMessageId": "m0", "text": "x", "cwd": str(root)}, headers=bare) as r:
                assert r.status == 403 and (await r.json())["error"]["code"] == "cwd_not_allowed"
            async with s.post(url, json={"clientMessageId": "m1", "text": "x", "cwd": str(root / "app")}, headers=AUTH) as r:
                assert r.status == 202
            await _turn_over(hub)
            async with s.post(url, json={"clientMessageId": "m2", "text": "again"}, headers=AUTH) as r:
                assert r.status == 202
            await _turn_over(hub)
        assert [m.cwd for m in sink.submitted] == [str((root / "app").resolve())] * 2
    finally:
        await hub.stop()


async def test_the_http_hub_and_the_tool_server_say_the_port_they_were_given() -> None:
    hub = HttpHub("127.0.0.1", 0, TokenCallers({}))
    class _Runner:  # what start() reads of the runner: the names it logs
        names: tuple[str, ...] = ()

    server = ToolServer(_Runner(), tokens={}, port=0)  # type: ignore[arg-type]
    assert hub.port == 0 and server.port == 0
    await hub.start()
    await server.start()
    try:
        assert hub.port > 0 and server.port > 0 and hub.port != server.port
    finally:
        await hub.stop()
        await server.stop()
