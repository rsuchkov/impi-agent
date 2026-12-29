# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The engine's model proxy (``crucible.model_proxy``): a model called with a
person's own account, through the tool server's doors."""

import json
from dataclasses import dataclass

import aiohttp
import pytest
import yarl
from aiohttp import web

from crucible.config import ModelUpstream
from crucible.model_proxy import ModelProxy, model_proxy_env
from crucible.ports.agent.runtime import MODEL_PROXY_ENV
from crucible.ports.chat.directory import StaticDirectory
from crucible.ports.connections import (
    REASON_NEVER,
    AccessToken,
    NotConnected,
    ProviderAccount,
    TokenGrant,
)
from crucible.ports.conversation import SessionConversation
from crucible.ports.turn import TurnScope
from crucible.testing.directory import SAMPLE_AGENTS
from crucible.testing.servers import serve_app
from crucible.tools.proofs import SessionProofBook
from crucible.tools.registry import ToolRegistry
from crucible.tools.runner import ToolRunner
from crucible.tools.server import ToolServer
from crucible.turns import TurnRegistry

HEADERS = {"X-Tool-Token": "tok", "X-Runtime-Session": "assistant--conv", "Authorization": "Bearer the-proof"}


@dataclass
class _Upstream:
    """A model provider: records what it was asked, answers what it is told to."""

    status: int = 200
    seen: list = None  # type: ignore[assignment]
    runner: web.AppRunner | None = None
    port: int = 0  # the system's choice, once started

    def __post_init__(self) -> None:
        self.seen = []

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.seen.append((request.method, request.path_qs, dict(request.headers), await request.text()))
        if self.status != 200:
            return web.json_response({"error": {"message": "no"}}, status=self.status)
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for line in (b"data: one\n\n", b"data: two\n\n"):
            await response.write(line)
        await response.write_eof()
        return response

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.runner, self.port = await serve_app(app)

    async def stop(self) -> None:
        assert self.runner is not None
        await self.runner.cleanup()


class _Access:
    """A person's connections: one provider connected, or none."""

    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.forgotten: list[TokenGrant] = []

    @property
    def providers(self) -> tuple[str, ...]:
        return ("openai",)

    async def grant(self, provider: str) -> TokenGrant:
        if not self.connected:
            raise NotConnected("u-7", provider, reason=REASON_NEVER)
        return TokenGrant(
            provider=provider, token=AccessToken("sk-person"), account=ProviderAccount("acc", "person", "", ""),
            connect_id="c1", version=1,
        )

    async def forget(self, grant: TokenGrant) -> None:
        self.forgotten.append(grant)

    async def account(self, provider: str):
        return None


async def _server(proxy: ModelProxy, access: _Access, *, turns: TurnRegistry, proofs: SessionProofBook | None = None) -> ToolServer:
    async def resolver(agent: str, rsid: str):
        if rsid == "assistant--shared":
            return SessionConversation("C2", "u-7", kind="channel", direct=False, gateway="mattermost")
        return SessionConversation("C1", "u-7" if rsid == "assistant--conv" else "", kind="dm", direct=True, gateway="mattermost")

    server = ToolServer(
        ToolRunner(
            ToolRegistry(()),
            directory=StaticDirectory(SAMPLE_AGENTS),
            admins={},
            allowlists={},
            conversation_resolver=resolver,  # type: ignore[arg-type]
            connections=lambda a, u, g, t: access if u else None,  # type: ignore[arg-type]
            turns=turns,
        ),
        tokens={"tok": "assistant"},
        port=0,
        conversation_resolver=resolver,  # type: ignore[arg-type]
        connections=lambda a, u, g, t: access if u else None,  # type: ignore[arg-type]
        turns=turns,
        session_proofs=proofs,
        model_proxy=proxy,
    )
    await server.start()
    return server


async def test_a_model_call_is_signed_with_the_persons_account_and_streamed_back() -> None:
    upstream = _Upstream()
    await upstream.start()
    access = _Access()
    turns = TurnRegistry()
    proxy = ModelProxy({"openai": ModelUpstream(f"http://127.0.0.1:{upstream.port}/v1")})
    server = await _server(proxy, access, turns=turns)
    try:
        async with turns.bind("assistant--conv", TurnScope(turn_id="t1", credential="connection:openai")), aiohttp.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{server.port}/models/openai/responses?stream=true", json={"model": "gpt-5"}, headers=HEADERS) as resp:
                assert resp.status == 200 and resp.headers["Content-Type"] == "text/event-stream"
                assert await resp.read() == b"data: one\n\ndata: two\n\n"
        ((method, path, headers, body),) = upstream.seen
        assert (method, path, json.loads(body)) == ("POST", "/v1/responses?stream=true", {"model": "gpt-5"})
        # The person's token, in the upstream's form; nothing of the proxy's own doors.
        assert headers["Authorization"] == "Bearer sk-person"
        assert "X-Tool-Token" not in headers and "X-Runtime-Session" not in headers and "X-Session-Proof" not in headers
        assert access.forgotten == []
    finally:
        await server.stop()
        await upstream.stop()


async def test_a_token_the_provider_refuses_ends_that_connection_and_asks_for_it() -> None:
    upstream = _Upstream(status=401)
    await upstream.start()
    access = _Access()
    turns = TurnRegistry()
    proxy = ModelProxy({"anthropic": ModelUpstream(f"http://127.0.0.1:{upstream.port}", auth="x-api-key")})
    server = await _server(proxy, access, turns=turns)
    try:
        scope = TurnScope(turn_id="t1", credential="connection:anthropic")
        async with turns.bind("assistant--conv", scope), aiohttp.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{server.port}/models/anthropic/v1/messages", json={}, headers=HEADERS) as resp:
                assert resp.status == 401
        ((_, _, headers, _),) = upstream.seen
        assert headers["x-api-key"] == "sk-person" and "Authorization" not in headers
        assert [g.connect_id for g in access.forgotten] == ["c1"]
        assert "connection_wanted:anthropic" in scope.flags
    finally:
        await server.stop()
        await upstream.stop()


async def test_the_proxys_refusals(monkeypatch) -> None:
    turns = TurnRegistry()
    proofs = SessionProofBook()
    proxy = ModelProxy({"openai": ModelUpstream("http://127.0.0.1:1")})
    access = _Access(connected=False)
    server = await _server(proxy, access, turns=turns, proofs=proofs)
    proof = proofs.issue("assistant--conv")
    proven = {**HEADERS, "X-Session-Proof": proof}
    try:
        async with aiohttp.ClientSession() as s:
            async def call(path: str, headers: dict) -> tuple[int, dict]:
                url = yarl.URL(f"http://127.0.0.1:{server.port}{path}", encoded=True)  # as written, dots and all
                async with s.post(url, json={}, headers=headers) as resp:
                    return resp.status, await resp.json()

            assert (await call("/models/openai/responses", {**proven, "X-Tool-Token": "nope"}))[0] == 401  # not an agent's token
            assert (await call("/models/openai/responses", {**proven, "X-Session-Proof": "wrong"}))[0] == 403  # session not proven
            status, body = await call("/models/openai/responses", proven)
            assert (status, body["error"]) == (403, "no turn is running")  # a model is called within a turn alone
            on_account = TurnScope(turn_id="t1", credential="connection:openai")
            async with turns.bind("assistant--conv", on_account):
                status, body = await call("/models/openai/responses", {**proven, "X-Runtime-Session": "assistant--nobody"})
                assert status == 403  # the other session's turn is not running either
            async with turns.bind("assistant--conv", TurnScope(turn_id="t2")):
                status, body = await call("/models/openai/responses", proven)
                assert status == 403 and "does not run on that account" in body["error"]  # a turn on the platform's key
            async with turns.bind("assistant--conv", TurnScope(turn_id="t2b", credential="connection:gitlab")):
                status, body = await call("/models/openai/responses", proven)
                assert status == 403 and "does not run on that account" in body["error"]  # another provider's account
            async with turns.bind("assistant--nobody", TurnScope(turn_id="t3", credential="connection:openai")):
                status, body = await call("/models/openai/responses", {**proven, "X-Runtime-Session": "assistant--nobody", "X-Session-Proof": proofs.issue("assistant--nobody")})
                assert status == 403 and "acts for nobody" in body["error"]  # no person behind the conversation
            async with turns.bind("assistant--shared", TurnScope(turn_id="t3b", credential="connection:openai")):
                status, body = await call("/models/openai/responses", {**proven, "X-Runtime-Session": "assistant--shared", "X-Session-Proof": proofs.issue("assistant--shared")})
                assert status == 403 and "own conversation alone" in body["error"]  # a conversation several people read
            async with turns.bind("assistant--conv", TurnScope(turn_id="t4", credential="connection:gitlab")):
                status, body = await call("/models/gitlab/responses", proven)
                assert (status, body["error"]["type"]) == (404, "no_upstream")
            async with turns.bind("assistant--conv", on_account):
                status, body = await call("/models/openai/../admin/x", proven)
                assert (status, body["error"]["type"]) == (400, "bad_path")  # the path stays under the endpoint
                status, body = await call("/models/openai/%2e%2e/admin/x", proven)
                assert (status, body["error"]["type"]) == (400, "bad_path")
                status, body = await call("/models/openai/v1//responses", proven)
                assert (status, body["error"]["type"]) == (400, "bad_path")
                status, body = await call("/models/openai/responses", proven)
                assert (status, body["error"]["type"]) == (401, "not_connected")  # the person has no account there
            access.connected = True
            async with turns.bind("assistant--conv", on_account):
                status, body = await call("/models/openai/responses", proven)
                assert (status, body["error"]["type"]) == (502, "upstream_unreachable")
    finally:
        await server.stop()


def test_the_route_a_process_is_started_with() -> None:
    env = model_proxy_env("http://impi:8422/", "openai-personal", "openai")
    assert json.loads(env[MODEL_PROXY_ENV]) == {"url": "http://impi:8422/models/openai-personal", "provider": "openai"}


def test_the_server_with_a_proxy_needs_its_doors_and_the_settings_to_agree(tmp_path) -> None:
    from crucible.config import ToolSettings
    from crucible.tools import ToolWiring

    on = ToolWiring(
        ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900, model_proxy_enabled=True),
        registry=ToolRegistry(()), data_dir=str(tmp_path), interactivity_on=False, connections_on=True,
    )
    build = {"directory": StaticDirectory(SAMPLE_AGENTS), "interaction_svc": None, "dotenv_path": str(tmp_path / "none.env")}
    access = lambda a, u, g, t: None  # noqa: E731
    runner = on.build_runner(**build, connections=access)  # type: ignore[arg-type]
    assert runner is not None
    with pytest.raises(ValueError, match="disagree"):
        on.build_server(runner, connections=access)
    # Every door a proxied call goes through, or every call would be refused
    # at run time with nothing said at start.
    with pytest.raises(ValueError, match="needs turns=, conversation_resolver=, connections="):
        on.build_server(runner, model_proxy=ModelProxy({}))
    resolver = lambda agent, session: None  # noqa: E731
    with pytest.raises(ValueError, match=r"needs conversation_resolver= —"):
        on.build_server(runner, model_proxy=ModelProxy({}), turns=TurnRegistry(), connections=access)
    assert on.build_server(
        runner, model_proxy=ModelProxy({}), turns=TurnRegistry(), conversation_resolver=resolver,  # type: ignore[arg-type]
        connections=access,
    ) is not None
    off = ToolWiring(
        ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900),
        registry=ToolRegistry(()), data_dir=str(tmp_path), interactivity_on=False, connections_on=True,
    )
    with pytest.raises(ValueError, match="disagree"):
        off.build_server(runner, connections=access, model_proxy=ModelProxy({}))
    assert off.model_proxy_route("openai", "openai") is None
    assert on.model_proxy_route("openai", "openai") == model_proxy_env("http://127.0.0.1:8422", "openai", "openai")
