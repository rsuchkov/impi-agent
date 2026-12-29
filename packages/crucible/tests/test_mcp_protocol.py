# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The least of MCP: list and call — over HTTP and over stdio, in both eras."""

import asyncio
import json
import sys

import httpx
import pytest

from crucible.mcp.protocol import (
    LEGACY_VERSION,
    MODERN_VERSION,
    PROTOCOL,
    REFUSED,
    UNREACHABLE,
    UNSUPPORTED,
    HttpTransport,
    McpClient,
    McpError,
    StdioTransport,
)
from crucible.testing.mcp_http import ASK, ECHO, WIPE, FakeMcpHttp
from crucible.testing.mcp_stdio_server import STDIO_SERVER_SCRIPT


async def test_http_speaks_the_current_revision_with_metadata_in_the_body_and_the_headers() -> None:
    server = FakeMcpHttp(tools=[ECHO, WIPE, ASK])
    await server.start()
    client = McpClient(HttpTransport(server.url, {"X-Team": "ops"}))
    try:
        tools = await client.list_tools()
        assert [t.name for t in tools] == ["echo", "wipe", "ask"] and tools[0].title == "Echo"
        assert tools[1].annotations == {"destructiveHint": True}
        assert client.version == MODERN_VERSION and client.legacy is False
        assert client.server_info["name"] == "fake-http"  # from the result's _meta
        result = await client.call_tool("echo", {"text": "hi"})
        assert result.text == "echo: hi" and result.structured is None and result.is_error is False
        assert (await client.call_tool("wipe", {})).structured == {"wiped": True}
        assert (await client.call_tool("nothing", {})).is_error is True
        name, args, headers = server.calls[0]
        assert (name, args) == ("echo", {"text": "hi"})
        assert headers["X-Team"] == "ops" and headers["MCP-Protocol-Version"] == MODERN_VERSION
        assert headers["Mcp-Method"] == "tools/call" and headers["Mcp-Name"] == "echo"
        assert "Mcp-Session-Id" not in headers and server.sessions == 0  # no handshake, no session
        meta = server.requests[-1]["params"]["_meta"]
        assert meta["io.modelcontextprotocol/protocolVersion"] == MODERN_VERSION
        assert meta["io.modelcontextprotocol/clientInfo"]["name"] == "crucible"
        assert meta["io.modelcontextprotocol/clientCapabilities"] == {}
        # A server that wants more from the person or the model is told no.
        with pytest.raises(McpError) as caught:
            await client.call_tool("ask", {})
        assert caught.value.code == UNSUPPORTED
    finally:
        await client.close()
        await server.stop()


async def test_http_falls_back_to_the_handshake_for_a_legacy_server_and_keeps_its_session() -> None:
    server = FakeMcpHttp(era="legacy")
    await server.start()
    client = McpClient(HttpTransport(server.url))
    try:
        assert [t.name for t in await client.list_tools()] == ["echo", "wipe"]
        assert client.legacy is True and client.version == LEGACY_VERSION
        assert client.server_info == {"name": "fake-http", "version": "1"}  # from initialize
        assert (await client.call_tool("echo", {"text": "hi"})).text == "echo: hi"
        assert server.sessions == 1 and server.calls[0][2]["Mcp-Session-Id"] == "s1"
        methods = [m["method"] for m in server.requests]
        assert methods[:3] == ["tools/list", "initialize", "notifications/initialized"]  # modern first, then the handshake
        assert "_meta" not in server.requests[-1]["params"]  # legacy requests carry none
    finally:
        await client.close()
        await server.stop()


async def test_http_takes_the_version_a_modern_server_offers_or_says_none_is_shared() -> None:
    older = FakeMcpHttp(supported=("2025-11-25",))  # modern server that only speaks the handshake era
    await older.start()
    client = McpClient(HttpTransport(older.url))
    try:
        assert [t.name for t in await client.list_tools()] == ["echo", "wipe"]
        assert client.legacy is True and older.sessions == 1
        assert [m["method"] for m in older.requests][:2] == ["tools/list", "initialize"]
    finally:
        await client.close()
        await older.stop()
    newer = FakeMcpHttp(supported=("2027-01-01",))
    await newer.start()
    client = McpClient(HttpTransport(newer.url))
    try:
        with pytest.raises(McpError, match="2027-01-01") as caught:
            await client.list_tools()
        assert caught.value.code == PROTOCOL
    finally:
        await client.close()
        await newer.stop()


async def test_a_modern_servers_refusal_is_reported_not_taken_for_a_legacy_server() -> None:
    """A 400 with a modern error in it (a capability this client lacks) is the
    answer; only a 400 with no such error means the handshake era."""
    server = FakeMcpHttp(reject=-32021)
    await server.start()
    client = McpClient(HttpTransport(server.url))
    try:
        with pytest.raises(McpError) as caught:
            await client.list_tools()
        assert caught.value.rpc_code == -32021 and caught.value.code == REFUSED
        assert client.legacy is False and [m["method"] for m in server.requests] == ["tools/list"]
    finally:
        await client.close()
        await server.stop()


async def test_http_reads_a_one_message_event_stream_and_refuses_a_refusal() -> None:
    server = FakeMcpHttp(sse=True, token="s3cret")
    await server.start()
    try:
        client = McpClient(HttpTransport(server.url, {"Authorization": "Bearer s3cret"}))
        assert [t.name for t in await client.list_tools()] == ["echo", "wipe"]
        await client.close()
        stranger = McpClient(HttpTransport(server.url))
        with pytest.raises(McpError) as caught:
            await stranger.list_tools()
        assert caught.value.code == REFUSED
        await stranger.close()
        nobody = McpClient(HttpTransport("http://127.0.0.1:8599/mcp"))
        with pytest.raises(McpError) as caught:
            await nobody.list_tools()
        assert caught.value.code == UNREACHABLE
        await nobody.close()
    finally:
        await server.stop()


async def test_stdio_probes_the_servers_era_and_runs_it_with_only_the_declared_environment() -> None:
    client = McpClient(StdioTransport(sys.executable, [STDIO_SERVER_SCRIPT], env={"FAKE_VERSION": "7"}))
    try:
        tools = await client.list_tools()
        assert [t.name for t in tools] == ["echo", "wipe"]
        assert client.legacy is False
        assert client.server_info == {"name": "fake-stdio", "version": "7"}  # the env reached the child
        assert (await client.call_tool("echo", {"text": "yo"})).text == "echo: yo"
        assert (await client.call_tool("wipe", {})).structured == {"wiped": True}
    finally:
        await client.close()
    legacy = McpClient(StdioTransport(sys.executable, [STDIO_SERVER_SCRIPT], env={"FAKE_ERA": "legacy"}))
    try:
        assert [t.name for t in await legacy.list_tools()] == ["echo", "wipe"]
        assert legacy.legacy is True and legacy.version == LEGACY_VERSION
        assert (await legacy.call_tool("echo", {"text": "old"})).text == "echo: old"
    finally:
        await legacy.close()


async def test_a_stdio_server_that_cannot_start_or_died_is_said_so() -> None:
    client = McpClient(StdioTransport("/no/such/binary"))
    with pytest.raises(McpError) as caught:
        await client.list_tools()
    assert caught.value.code == UNREACHABLE
    await client.close()

    transport = StdioTransport(sys.executable, [STDIO_SERVER_SCRIPT], timeout_s=1.0)
    client = McpClient(transport)
    try:
        await client.list_tools()
        process = transport._process
        assert process is not None
        process.kill()
        await process.wait()
        await asyncio.sleep(0)
        # A dead child ends this transport: the next request says so rather
        # than starting a process the client never greeted.
        with pytest.raises(McpError) as caught:
            await client.call_tool("echo", {"text": "again"})
        assert caught.value.code == UNREACHABLE
    finally:
        await client.close()


async def test_the_client_keeps_the_listings_ttl_and_hears_a_servers_notification() -> None:
    http = FakeMcpHttp(ttl_ms=90_000)
    await http.start()
    client = McpClient(HttpTransport(http.url))
    try:
        assert client.list_ttl_s is None
        await client.list_tools()
        assert client.list_ttl_s == 90.0
        http.ttl_ms = None
        await client.list_tools()
        assert client.list_ttl_s is None  # the server stopped saying
    finally:
        await client.close()
        await http.stop()

    heard: list[str] = []
    stdio = McpClient(StdioTransport(sys.executable, [STDIO_SERVER_SCRIPT], env={"FAKE_CHANGE_AFTER_LIST": "1"}))
    stdio.on_notification = heard.append
    try:
        first = await stdio.list_tools()
        for _ in range(200):
            if heard:
                break
            await asyncio.sleep(0.01)
        assert heard == ["notifications/tools/list_changed"]
        second = await stdio.list_tools()
        assert first[0].description != second[0].description
    finally:
        await stdio.close()


async def test_an_error_says_whether_the_request_left() -> None:
    """A request that never left may be sent again; one that did may have run."""
    closed = McpClient(HttpTransport("http://127.0.0.1:1/mcp"))
    with pytest.raises(McpError) as caught:
        await closed.list_tools()
    assert caught.value.code == UNREACHABLE and caught.value.sent is False
    await closed.close()

    slow = FakeMcpHttp(hold_calls=True)  # takes the call, answers only when stopped
    await slow.start()
    client = McpClient(HttpTransport(slow.url, timeout_s=0.1))
    try:
        with pytest.raises(McpError) as caught:
            await client.call_tool("echo", {"text": "x"})
        assert caught.value.code == UNREACHABLE and caught.value.sent is True  # ReadTimeout: it arrived
    finally:
        await client.close()
        await slow.stop()

    missing = McpClient(StdioTransport("/no/such/binary"))
    with pytest.raises(McpError) as caught:
        await missing.list_tools()
    assert caught.value.sent is False
    await missing.close()
    # The silent server is asked its era first, for no longer than its
    # transport's own timeout: not the probe's 5 s.
    quiet = McpClient(StdioTransport(sys.executable, ["-c", "import time; time.sleep(5)"], timeout_s=0.2))
    with pytest.raises(McpError) as caught:
        async with asyncio.timeout(3):
            await quiet.list_tools()
    assert caught.value.code == UNREACHABLE and caught.value.sent is True  # written, never answered
    await quiet.close()


async def test_a_refused_call_carries_the_status_the_server_answered() -> None:
    """A 401 is what ends a person's connection; the tool can only act on it
    when the transport says which status it was."""
    locked = FakeMcpHttp(token="right")
    await locked.start()
    client = McpClient(HttpTransport(locked.url, {"Authorization": "Bearer wrong"}))
    try:
        with pytest.raises(McpError) as caught:
            await client.list_tools()
        assert (caught.value.code, caught.value.status) == (REFUSED, 401)
    finally:
        await client.close()
        await locked.stop()


def _session_era_sdk(refusal: str | None, log: list[httpx.Request], code: int = -32600) -> httpx.MockTransport:
    """A server of the session era on a 2025 SDK: a request speaking a version
    it does not support is an HTTP 400 with ``code`` and ``refusal`` for words
    (None: an invalid request that says nothing of versions)."""

    def handle(request: httpx.Request) -> httpx.Response:
        log.append(request)
        if request.method == "DELETE":
            return httpx.Response(204)
        message = json.loads(request.content)
        if request.headers.get("MCP-Protocol-Version") == MODERN_VERSION:
            error = {"code": code, "message": refusal or "Bad Request: Invalid params"}
            return httpx.Response(400, json={"jsonrpc": "2.0", "id": None, "error": error})
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "initialize":
            result = {"protocolVersion": LEGACY_VERSION, "capabilities": {"tools": {}}, "serverInfo": {"name": "sdk"}}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result},
                                  headers={"Mcp-Session-Id": "abc"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": {"tools": [ECHO]}})

    return httpx.MockTransport(handle)


SDK_REFUSAL = (
    "Bad Request: Unsupported MCP-Protocol-Version 2026-07-28; supported: 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25"
)
# The 2025 SDKs' words for the same refusal: (code, message, versions it lists).
SDK_REFUSALS = [
    (-32600, SDK_REFUSAL, ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")),
    # TypeScript SDK (server/webStandardStreamableHttp.js, validateProtocolVersion).
    (-32000, "Bad Request: Unsupported protocol version: 2026-07-28 (supported versions: 2025-11-25, 2025-06-18, 2025-03-26)",
     ("2025-11-25", "2025-06-18", "2025-03-26")),
    # Python SDK 1.x.
    (-32600, "Bad Request: Unsupported protocol version: 2026-07-28. Supported versions: 2024-11-05, 2025-06-18, 2025-11-25",
     ("2024-11-05", "2025-06-18", "2025-11-25")),
]


@pytest.mark.parametrize(("code", "words", "listed"), SDK_REFUSALS)
async def test_a_2025_sdks_refusal_of_the_version_in_words_agrees_on_one_it_lists(code, words, listed) -> None:
    log: list[httpx.Request] = []
    client = McpClient(HttpTransport("http://sdk/mcp", http=httpx.AsyncClient(transport=_session_era_sdk(words, log, code))))
    try:
        assert [t.name for t in await client.list_tools()] == ["echo"]
        assert client.version == LEGACY_VERSION and client.legacy is True
        methods = [json.loads(r.content)["method"] for r in log]
        assert methods == ["tools/list", "initialize", "notifications/initialized", "tools/list"]
    finally:
        await client.close()
    refusal = McpError(REFUSED, words, rpc_code=code, status=400)
    assert refusal.refused_version is True and refusal.legacy_sign is False
    assert refusal.offered_versions == listed
    # Not at another status, nor with another code.
    assert McpError(REFUSED, words, rpc_code=code, status=404).refused_version is False
    assert McpError(REFUSED, words, rpc_code=-32602, status=400).refused_version is False


async def test_a_version_refusal_in_words_listing_none_this_client_speaks_is_said_so() -> None:
    older = "Unsupported MCP-Protocol-Version 2026-07-28; supported: 2024-11-05, 2025-06-18"
    client = McpClient(HttpTransport("http://sdk/mcp", http=httpx.AsyncClient(transport=_session_era_sdk(older, []))))
    try:
        with pytest.raises(McpError, match="2025-06-18") as caught:
            await client.list_tools()
        assert caught.value.code == PROTOCOL
    finally:
        await client.close()


@pytest.mark.parametrize(("code", "bare"), [
    (-32600, "Bad Request: Unsupported MCP-Protocol-Version 2026-07-28"),
    (-32000, "Bad Request: Unsupported protocol version: 2026-07-28"),
])
async def test_a_version_refusal_in_words_with_no_list_falls_back_to_the_handshake(code, bare) -> None:
    log: list[httpx.Request] = []
    client = McpClient(HttpTransport("http://sdk/mcp", http=httpx.AsyncClient(transport=_session_era_sdk(bare, log, code))))
    try:
        assert [t.name for t in await client.list_tools()] == ["echo"]
        assert client.legacy is True
        assert [json.loads(r.content)["method"] for r in log][:2] == ["tools/list", "initialize"]
    finally:
        await client.close()


# How the 2025 SDKs' servers that keep sessions answer a request that opened
# none — before they look at its version.
SESSION_WANTED = [
    # TypeScript SDK (validateSession), stateful.
    (-32000, "Bad Request: Server not initialized"),
    (-32000, "Bad Request: Mcp-Session-Id header is required"),
    # Python SDK 1.x (StreamableHTTPServerTransport), stateful.
    (-32600, "Bad Request: Missing session ID"),
]


@pytest.mark.parametrize(("code", "words"), SESSION_WANTED)
async def test_a_server_that_asks_for_a_session_first_is_spoken_to_in_the_handshake_era(code, words) -> None:
    log: list[httpx.Request] = []
    client = McpClient(HttpTransport("http://sdk/mcp", http=httpx.AsyncClient(transport=_session_era_sdk(words, log, code))))
    try:
        assert [t.name for t in await client.list_tools()] == ["echo"]
        assert client.version == LEGACY_VERSION and client.legacy is True
        assert [json.loads(r.content)["method"] for r in log][:2] == ["tools/list", "initialize"]
    finally:
        await client.close()
    wants = McpError(REFUSED, words, rpc_code=code, status=400)
    assert wants.asks_for_a_session is True and wants.legacy_sign is True
    assert wants.refused_version is False
    # Not at another status, nor with another code.
    assert McpError(REFUSED, words, rpc_code=code, status=404).legacy_sign is False
    assert McpError(REFUSED, words, rpc_code=-32602, status=400).legacy_sign is False


async def test_an_invalid_request_that_says_nothing_of_versions_is_raised_as_it_was() -> None:
    log: list[httpx.Request] = []
    client = McpClient(HttpTransport("http://sdk/mcp", http=httpx.AsyncClient(transport=_session_era_sdk(None, log))))
    try:
        with pytest.raises(McpError) as caught:
            await client.list_tools()
        assert (caught.value.code, caught.value.rpc_code, caught.value.status) == (REFUSED, -32600, 400)
        assert caught.value.refused_version is False
        assert client.legacy is False and len(log) == 1
    finally:
        await client.close()


async def test_the_request_that_ends_a_session_carries_the_sessions_headers() -> None:
    """A server that wants a credential on every request wants it on the
    DELETE that ends the session too; without it the session stays open."""
    log: list[httpx.Request] = []
    transport = HttpTransport(
        "http://sdk/mcp", {"Authorization": "Bearer person", "X-Team": "ops"},
        http=httpx.AsyncClient(transport=_session_era_sdk(SDK_REFUSAL, log)),
    )
    client = McpClient(transport)
    await client.list_tools()
    await client.close()
    ended = log[-1]
    assert ended.method == "DELETE"
    assert ended.headers["Authorization"] == "Bearer person" and ended.headers["X-Team"] == "ops"
    assert ended.headers["Mcp-Session-Id"] == "abc" and ended.headers["MCP-Protocol-Version"] == LEGACY_VERSION
