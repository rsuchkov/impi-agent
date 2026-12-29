# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The callback receiver's secret path: the one thing standing in for a
signature on a platform's callback."""

import logging
from pathlib import Path

import aiohttp
import pytest

from crucible.gateways.mattermost import MattermostCallbackCodec
from crucible.interactions import (
    InteractionDispatcher,
    InteractionsServer,
    MappingPresence,
)
from crucible.interactions.pending_ui import PendingUiRequests
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.presence import presence_of
from tests.test_commands import SinkSpy

SECRET = "k2Xy8qLmN0pRsTuVwZ"


async def _server(store, *, secret: str, **over) -> InteractionsServer:
    dispatcher = InteractionDispatcher(
        store, presence_of(object(), sink=SinkSpy()), PendingUiRequests(), store  # type: ignore[arg-type]
    )
    server = InteractionsServer(
        dispatcher, MattermostCallbackCodec(), MappingPresence({}),
        host="127.0.0.1", port=0, secret=secret, **over,
    )
    await server.start()
    return server


async def _post(port: int, path: str, payload: dict) -> int:
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port}{path}", json=payload) as resp:
            return resp.status


async def test_nothing_answers_off_the_secret_path(tmp_path: Path) -> None:
    """Bare paths, a wrong secret, a right secret on another endpoint's shape:
    all 403. Only the exact path the platform was handed reaches a handler."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server = await _server(store, secret=SECRET)
    click = {"user_id": "u1", "context": {"token": "nope", "value": "Yes"}}
    try:
        assert await _post(server.port, "/interact", click) == 403
        assert await _post(server.port, "/dialog", {"state": "x", "submission": {}}) == 403
        assert await _post(server.port, f"/{SECRET[:-1]}x/interact", click) == 403
        assert await _post(server.port, f"/{SECRET}/interact", click) == 200  # routed: buttons retired
        assert await _post(server.port, f"/{SECRET}/dialog", {"state": "x", "submission": {}}) == 200
    finally:
        await server.stop()
        await store.close()


async def test_the_command_route_also_lives_under_the_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A command off the path is refused by the guard, before the command token
    is even looked at; on the path it reaches the command handler."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server = await _server(store, secret=SECRET)
    try:
        with caplog.at_level(logging.WARNING, logger="crucible.interactions.server"):
            async with aiohttp.ClientSession() as s:
                async with s.post(f"http://127.0.0.1:{server.port}/command/assistant", data={}) as r:
                    assert r.status == 403
                caplog.clear()
                async with s.post(f"http://127.0.0.1:{server.port}/{SECRET}/command/assistant", data={}) as r:
                    assert r.status == 403  # the command handler: no tokens configured
        assert "secret path" not in caplog.text  # the guard let it through
    finally:
        await server.stop()
        await store.close()


async def test_a_mismatch_is_logged_with_the_fix(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server = await _server(store, secret=SECRET)
    try:
        with caplog.at_level(logging.WARNING, logger="crucible.interactions.server"):
            await _post(server.port, "/interact", {"user_id": "u1", "context": {}})
        assert "INTEGRATIONS_SECRET" in caplog.text and "register it again" in caplog.text
        assert SECRET not in caplog.text
    finally:
        await server.stop()
        await store.close()


async def test_the_startup_log_masks_the_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    with caplog.at_level(logging.INFO, logger="crucible.interactions.server"):
        server = await _server(store, secret=SECRET)
    try:
        assert "/<secret>/interact" in caplog.text
        assert SECRET not in caplog.text
        assert "trusted on arrival" not in caplog.text
    finally:
        await server.stop()
        await store.close()


async def test_without_a_secret_the_bare_routes_answer_and_a_warning_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    with caplog.at_level(logging.WARNING, logger="crucible.interactions.server"):
        server = await _server(store, secret="")
    try:
        assert "INTEGRATIONS_SECRET" in caplog.text
        assert await _post(server.port, "/interact", {"user_id": "u1", "context": {"token": "nope"}}) == 200
    finally:
        await server.stop()
        await store.close()


async def test_the_right_secret_on_a_wrong_route_is_not_a_refusal_and_is_never_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A GET on the right URL, a trailing slash, an unknown endpoint under the
    secret: aiohttp's 404/405, never a 403 — and the secret stays out of the log
    whatever happens."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server = await _server(store, secret=SECRET)
    try:
        with caplog.at_level(logging.WARNING, logger="crucible.interactions.server"):
            async with aiohttp.ClientSession() as s:
                async with s.get(f"http://127.0.0.1:{server.port}/{SECRET}/interact") as r:
                    assert r.status == 405
                async with s.post(f"http://127.0.0.1:{server.port}/{SECRET}/nothing", json={}) as r:
                    assert r.status == 404
                async with s.post(f"http://127.0.0.1:{server.port}/wrong-but-long-enough/interact", json={}) as r:
                    assert r.status == 403
        assert SECRET not in caplog.text
        assert "callback to /wrong-but-long-enough/interact refused" in caplog.text
    finally:
        await server.stop()
        await store.close()


async def test_the_access_log_never_writes_the_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """aiohttp logs every request's path; on this receiver the path carries the
    secret, so the access log masks it."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server = await _server(store, secret=SECRET)
    try:
        with caplog.at_level(logging.INFO, logger="aiohttp.access"):
            await _post(server.port, f"/{SECRET}/interact", {"user_id": "u1", "context": {"token": "x"}})
        access = [r.getMessage() for r in caplog.records if r.name == "aiohttp.access"]
        assert access and SECRET not in "\n".join(access)
        assert "/<secret>/interact" in access[0]
    finally:
        await server.stop()
        await store.close()


async def test_a_refusal_names_the_setting_of_the_application_that_owns_the_receiver(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The broker reuses this receiver; its operator fixes WARD_CALLBACK_SECRET,
    not the engine's setting."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    server = await _server(store, secret=SECRET, secret_setting="WARD_CALLBACK_SECRET")
    try:
        with caplog.at_level(logging.WARNING, logger="crucible.interactions.server"):
            await _post(server.port, "/interact", {"user_id": "u1", "context": {}})
        assert "WARD_CALLBACK_SECRET" in caplog.text and "INTEGRATIONS_SECRET" not in caplog.text
    finally:
        await server.stop()
        await store.close()


async def test_the_receiver_says_the_port_it_was_given(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    dispatcher = InteractionDispatcher(
        store, presence_of(object(), sink=SinkSpy()), PendingUiRequests(), store  # type: ignore[arg-type]
    )
    server = InteractionsServer(dispatcher, MattermostCallbackCodec(), MappingPresence({}), host="127.0.0.1", port=0)
    assert server.port == 0
    with caplog.at_level(logging.INFO, logger="crucible.interactions.server"):
        await server.start()
    try:
        assert server.port > 0
        # Both lines name the port it got, not the 0 it was built with.
        assert f"http://127.0.0.1:{server.port} " in caplog.text
        assert f"reaches port {server.port} " in caplog.text
        assert await _post(server.port, "/interact", {}) == 200  # no secret: the bare path answers
    finally:
        await server.stop()
        await store.close()
