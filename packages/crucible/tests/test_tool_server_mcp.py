# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The tool server's MCP route: a model that speaks MCP reaches the engine's
tools through the same door as a post to ``/tool/{name}`` — the agent's token,
the conversation's session and its proof — and is answered in the protocol's
current revision."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, ClassVar

import aiohttp

from crucible.mcp import protocol as mcp_protocol
from crucible.ports.tool_service import ToolDoor
from crucible.tools import SessionProofBook, mcp_route
from crucible.tools.base import Tool, ToolContext, ToolError
from crucible.tools.registry import ToolRegistry
from crucible.tools.runner import ToolRunner
from crucible.tools.server import ToolServer

VERSION = "2026-07-28"


class _Directory:
    def list_agents(self) -> list:
        return []


class _Whoami(Tool):
    name: ClassVar[str] = "whoami"
    description: ClassVar[str] = "says which conversation called it"
    parameters: ClassVar[dict[str, Any]] = {"type": "object", "properties": {"q": {"type": "integer"}}}

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return {"session": ctx.runtime_session_id, "args": args}


class _Refuses(_Whoami):
    name: ClassVar[str] = "refuses"

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        raise ToolError("no such channel")


class _Telemetry:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def record(self, event: Any) -> None:
        self.events.append(event)


@asynccontextmanager
async def _serving(book: SessionProofBook, telemetry: _Telemetry) -> AsyncIterator[str]:
    server = ToolServer(
        ToolRunner(
            ToolRegistry((_Whoami(), _Refuses())),  # type: ignore[arg-type]
            directory=_Directory(),  # type: ignore[arg-type]
            admins={},
            allowlists={"assistant": frozenset({"whoami", "refuses"})},
            # Conversation b was given whoami alone.
            session_allowlists={"assistant--b": frozenset({"whoami"})},
            telemetry=telemetry,
        ),
        tokens={"tok": "assistant"},
        port=0,
        session_proofs=book,
    )
    await server.start()
    try:
        yield f"http://127.0.0.1:{server.port}"
    finally:
        await server.stop()


def _rpc(method: str, rid: Any = 1, **params: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        body["id"] = rid
    return body


def _versioned(**params: Any) -> dict[str, Any]:
    return {**params, "_meta": {"io.modelcontextprotocol/protocolVersion": VERSION}}


async def test_a_model_speaking_mcp_discovers_lists_and_calls_through_the_door() -> None:
    book, telemetry = SessionProofBook(), _Telemetry()
    async with _serving(book, telemetry) as url, aiohttp.ClientSession() as http:
        door_a = ToolDoor(url=url, token="tok")
        headers_a = {**door_a.headers("assistant--a", book.issue("assistant--a")), "MCP-Protocol-Version": VERSION}
        headers_b = {**door_a.headers("assistant--b", book.issue("assistant--b")), "MCP-Protocol-Version": VERSION}

        async def ask(body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
            async with http.post(door_a.mcp_url, json=body, headers=headers) as resp:
                return resp.status, await resp.json()

        found = await ask(_rpc("server/discover"), headers_a)
        listed_a = await ask(_rpc("tools/list", **_versioned()), headers_a)
        listed_b = await ask(_rpc("tools/list", **_versioned()), headers_b)
        called = await ask(_rpc("tools/call", **_versioned(name="whoami", arguments={"q": 1})), headers_a)
        refused = await ask(_rpc("tools/call", **_versioned(name="refuses")), headers_a)
        narrowed = await ask(_rpc("tools/call", **_versioned(name="refuses")), headers_b)

    status, body = found
    assert status == 200 and body["id"] == 1
    assert body["result"]["supportedVersions"] == [VERSION] and body["result"]["resultType"] == "complete"
    assert body["result"]["capabilities"] == {"tools": {}} and body["result"]["ttlMs"] == 0
    # What each conversation may call: a's agent's whole set, b's own.
    assert sorted(t["name"] for t in listed_a[1]["result"]["tools"]) == ["refuses", "whoami"]
    assert listed_b[1]["result"]["tools"] == [{
        "name": "whoami", "description": "says which conversation called it",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "integer"}}},
    }]
    # The answer in text alone, the error as a result the model reads.
    assert called[1]["result"] == {
        "resultType": "complete", "isError": False,
        "content": [{"type": "text", "text": '{"session": "assistant--a", "args": {"q": 1}}'}],
    }
    assert refused[1]["result"]["isError"] is True and refused[1]["result"]["content"][0]["text"] == "tool error: no such channel"
    assert narrowed[1]["result"]["isError"] is True
    # Every call filed by the runner, as a post's would be.
    assert [(e.tool, e.outcome) for e in telemetry.events] == [
        ("whoami", "ok"), ("refuses", "error"), ("refuses", "not_in_conversation"),
    ]


async def test_the_door_refuses_a_caller_it_cannot_place_before_anything_runs() -> None:
    book, telemetry = SessionProofBook(), _Telemetry()
    proof_a = book.issue("assistant--a")
    book.issue("assistant--b")
    call = _rpc("tools/call", **_versioned(name="whoami"))
    async with _serving(book, telemetry) as url, aiohttp.ClientSession() as http:
        async def ask(body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
            async with http.post(f"{url}/mcp", json=body, headers={"MCP-Protocol-Version": VERSION, **headers}) as resp:
                return resp.status, await resp.json()

        no_token = await ask(call, {})
        wrong_token = await ask(_rpc("server/discover"), {"X-Tool-Token": "nope"})
        forged = await ask(call, {"X-Tool-Token": "tok", "X-Runtime-Session": "assistant--b", "X-Session-Proof": proof_a})
        no_session = await ask(call, {"X-Tool-Token": "tok"})
        # A browser's request, however placed: a page rebound to this address.
        from_a_page = await ask(call, {
            "X-Tool-Token": "tok", "X-Runtime-Session": "assistant--a", "X-Session-Proof": proof_a,
            "Origin": "http://evil.example",
        })

    assert no_token[0] == 401 and no_token[1]["error"]["message"] == "unauthorized" and no_token[1]["id"] == 1
    assert wrong_token[0] == 401
    assert forged[0] == 403 and forged[1]["error"]["message"] == "session not proven"
    assert no_session[0] == 403 and no_session[1]["error"]["message"] == "session required"
    assert from_a_page == (403, {"error": "origin not allowed"})
    # A refused call is filed under the tool it named; a refused discover is
    # not an attempt at a tool.
    assert [(e.agent, e.tool, e.outcome) for e in telemetry.events] == [
        ("", "whoami", "unauthorized"), ("assistant", "whoami", "no_session"), ("assistant", "whoami", "no_session"),
    ]


async def test_a_request_of_another_revision_or_shape_is_told_what_this_server_speaks() -> None:
    book, telemetry = SessionProofBook(), _Telemetry()
    async with _serving(book, telemetry) as url, aiohttp.ClientSession() as http:
        door = ToolDoor(url=url, token="tok")
        placed = door.headers("assistant--a", book.issue("assistant--a"))

        async def ask(body: Any, headers: dict[str, str] | None = None) -> tuple[int, Any]:
            async with http.post(door.mcp_url, json=body, headers={**placed, **(headers or {})}) as resp:
                return resp.status, (await resp.json() if resp.status != 202 else None)

        older = await ask(_rpc("tools/list"), {"MCP-Protocol-Version": "2025-11-25"})
        unversioned = await ask(_rpc("tools/list"))
        legacy_open = await ask(_rpc("initialize", protocolVersion="2025-11-25"))
        meta_only = await ask(_rpc("tools/list", **_versioned()))
        disagreeing = await ask(_rpc("tools/list", **_versioned()), {"MCP-Protocol-Version": "2025-11-25"})
        misnamed = await ask(_rpc("tools/list", **_versioned()), {"Mcp-Method": "tools/call"})
        discover_any = await ask(_rpc("server/discover"), {"MCP-Protocol-Version": "2025-11-25"})
        notification = await ask(_rpc("notifications/cancelled", rid=None, **_versioned()))
        unknown = await ask(_rpc("resources/list", **_versioned()))
        nameless = await ask(_rpc("tools/call", **_versioned(arguments={})))
        batch = await ask([_rpc("tools/list", **_versioned())])
        async with http.post(door.mcp_url, data=b"not json", headers=placed) as resp:
            not_json = resp.status, await resp.json()
        async with http.get(door.mcp_url, headers=placed) as resp:
            listening = resp.status

    assert older[0] == 400 and older[1]["error"]["code"] == -32022
    assert older[1]["error"]["data"] == {"supported": [VERSION], "requested": "2025-11-25"}
    assert unversioned[0] == 400 and legacy_open[0] == 400 and legacy_open[1]["error"]["code"] == -32022
    assert meta_only[0] == 200 and meta_only[1]["result"]["tools"]
    assert disagreeing[0] == 400 and disagreeing[1]["error"]["code"] == -32020
    assert misnamed[0] == 400 and misnamed[1]["error"]["code"] == -32020
    assert discover_any[0] == 200 and discover_any[1]["result"]["supportedVersions"] == [VERSION]
    assert notification == (202, None)
    assert unknown[1]["error"]["code"] == -32601 and nameless[1]["error"]["code"] == -32602
    assert batch[0] == 400 and batch[1]["error"]["code"] == -32600
    assert not_json[0] == 400 and not_json[1]["error"]["code"] == -32700
    assert listening == 405  # no stream to listen on: every answer comes with its request
    assert telemetry.events == []


def test_the_door_keeps_its_token_out_of_its_repr() -> None:
    door = ToolDoor(url="http://127.0.0.1:8422", token="s3cret-token")
    assert "s3cret-token" not in repr(door) and door.mcp_url == "http://127.0.0.1:8422/mcp"
    assert door.headers("assistant--a") == {"X-Tool-Token": "s3cret-token", "X-Runtime-Session": "assistant--a"}
    assert door.headers("assistant--a", "p")["X-Session-Proof"] == "p"


def test_the_door_speaks_the_words_the_engine_s_mcp_client_does() -> None:
    """The door and the client keep their own copies of the spec's words — the
    tool layer may not import the MCP client — so the copies are held equal
    here: a revision moved on one side and not the other fails this test, not
    a deployment."""
    assert mcp_route.MCP_VERSION == mcp_protocol.MODERN_VERSION
    for word in (
        "PROTOCOL_VERSION_HEADER", "METHOD_HEADER", "META_PROTOCOL_VERSION", "META_SERVER_INFO",
        "RESULT_COMPLETE", "ERROR_HEADER_MISMATCH", "ERROR_UNSUPPORTED_VERSION",
    ):
        assert getattr(mcp_route, word) == getattr(mcp_protocol, word), word
