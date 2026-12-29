# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The tool server's MCP route: the engine's tools as an MCP server, for a
runtime whose model speaks MCP rather than posting through an extension of
the engine's.

``POST /mcp`` stands behind the same door as ``POST /tool/{name}``: the
agent's token, the conversation's session and its proof are checked first
(``ToolServer``), and what reaches ``answer`` is a JSON-RPC request from a
caller already placed. It speaks the protocol's current revision
(2026-07-28), which is stateless — every request carries its version, in a
header and mirrored in its ``_meta``, and its method — so there is no
session to open and none to keep. ``server/discover`` says what the server
is, ``tools/list`` what the conversation's process may call right now
(``declared``), ``tools/call`` runs one through the runner, its answer in
text alone: a client given a structured result reads it instead of the
text, not beside it. A client of another revision is told which one to
speak.

The version words are the spec's. The tool layer keeps its own copy rather
than reach for the engine's MCP client (``crucible.mcp``), a source of tools
that sits above it.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from crucible.tools.runner import ToolRunner

logger = logging.getLogger(__name__)

# What the server says it is, and the revision it speaks, in the spec's words.
_SERVER_INFO = {"name": "engine", "version": "1"}
MCP_VERSION = "2026-07-28"
PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
METHOD_HEADER = "Mcp-Method"
META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
RESULT_COMPLETE = "complete"

METHOD_DISCOVER = "server/discover"
METHOD_LIST = "tools/list"
METHOD_CALL = "tools/call"

ERROR_PARSE = -32700
ERROR_INVALID_REQUEST = -32600
ERROR_METHOD_NOT_FOUND = -32601
ERROR_INVALID_PARAMS = -32602
ERROR_HEADER_MISMATCH = -32020
ERROR_UNSUPPORTED_VERSION = -32022
# The door's refusals, before the request was read as anything: the caller
# could not be placed.
ERROR_UNAUTHORIZED = -32001


class _Refused(Exception):
    """A request answered with a JSON-RPC error, and the HTTP status it goes with."""

    def __init__(self, code: int, message: str, *, status: int = 200, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.data = data


@dataclass(frozen=True)
class _Request:
    id: Any  # None for a notification
    method: str
    params: Mapping[str, Any]
    meta: Mapping[str, Any]


async def _read(request: web.Request) -> _Request:
    try:
        body = await request.json()
    except ValueError as exc:
        raise _Refused(ERROR_PARSE, "the body is not JSON", status=400) from exc
    if isinstance(body, list):
        raise _Refused(ERROR_INVALID_REQUEST, "one request per POST; batches are not supported", status=400)
    if not isinstance(body, Mapping) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        raise _Refused(ERROR_INVALID_REQUEST, "not a JSON-RPC 2.0 request", status=400)
    params = body.get("params") or {}
    if not isinstance(params, Mapping):
        raise _Refused(ERROR_INVALID_PARAMS, "params must be an object", status=400)
    meta = params.get("_meta") or {}
    if not isinstance(meta, Mapping):
        raise _Refused(ERROR_INVALID_PARAMS, "_meta must be an object", status=400)
    return _Request(id=body.get("id"), method=body["method"], params=params, meta=meta)


def _check_envelope(request: web.Request, rpc: _Request) -> None:
    """The revision a request asks for, in its header or its ``_meta`` — the
    two agreeing when both are there — and the method its header names, when
    it names one. ``server/discover`` is how a client finds the revision out,
    so it is answered whatever it asks for."""
    named = request.headers.get(METHOD_HEADER)
    if named is not None and named != rpc.method:
        raise _Refused(ERROR_HEADER_MISMATCH, f"{METHOD_HEADER} says {named!r}, the body {rpc.method!r}", status=400)
    if rpc.method == METHOD_DISCOVER:
        return
    in_header = request.headers.get(PROTOCOL_VERSION_HEADER)
    in_meta = rpc.meta.get(META_PROTOCOL_VERSION)
    if in_header is not None and in_meta is not None and in_header != in_meta:
        raise _Refused(ERROR_HEADER_MISMATCH, "the protocol version in _meta differs from the header", status=400)
    requested = in_header if in_header is not None else in_meta
    if requested != MCP_VERSION:
        raise _Refused(
            ERROR_UNSUPPORTED_VERSION, f"this server speaks {MCP_VERSION}",
            status=400, data={"supported": [MCP_VERSION], "requested": requested},
        )


def _result(rid: Any, result: Mapping[str, Any]) -> web.Response:
    return web.json_response({"jsonrpc": "2.0", "id": rid, "result": {"resultType": RESULT_COMPLETE, **result}})


def _error(rid: Any, refused: _Refused) -> web.Response:
    error: dict[str, Any] = {"code": refused.code, "message": refused.message}
    if refused.data is not None:
        error["data"] = refused.data
    return web.json_response({"jsonrpc": "2.0", "id": rid, "error": error}, status=refused.status)


async def answer(
    request: web.Request, runner: ToolRunner, *, agent: str, runtime_session_id: str,
    abandoned: Callable[[], bool] | None = None,
) -> web.Response:
    """Answer one MCP request from the conversation's process — ``agent`` and
    ``runtime_session_id`` are the door's findings, already proven."""
    rid: Any = None
    try:
        rpc = await _read(request)
        rid = rpc.id
        _check_envelope(request, rpc)
        if rpc.id is None:
            return web.Response(status=202)  # a notification: taken, nothing to say
        if rpc.method == METHOD_DISCOVER:
            return _result(rid, {
                "supportedVersions": [MCP_VERSION],
                # What the conversation may call changes from turn to turn.
                "ttlMs": 0,
                "cacheScope": "private",
                "capabilities": {"tools": {}},
                "serverInfo": dict(_SERVER_INFO),
                "_meta": {META_SERVER_INFO: dict(_SERVER_INFO)},
            })
        if rpc.method == METHOD_LIST:
            return _result(rid, {"tools": [
                {"name": tool.name, "description": tool.description, "inputSchema": dict(tool.parameters)}
                for tool in runner.declared(agent, runtime_session_id)
            ]})
        if rpc.method == METHOD_CALL:
            name = rpc.params.get("name")
            if not isinstance(name, str) or not name:
                raise _Refused(ERROR_INVALID_PARAMS, "tools/call names no tool")
            arguments = rpc.params.get("arguments") or {}
            if not isinstance(arguments, Mapping):
                raise _Refused(ERROR_INVALID_PARAMS, "arguments must be an object")
            called = await runner.call(agent, runtime_session_id, name, arguments, abandoned=abandoned)
            return _result(rid, {"content": [{"type": "text", "text": called.text}], "isError": called.is_error})
        raise _Refused(ERROR_METHOD_NOT_FOUND, f"{rpc.method}: not a method of this server")
    except _Refused as refused:
        return _error(rid, refused)


async def refuse(
    request: web.Request, runner: ToolRunner, *, agent: str, outcome: str, error: str, status: int,
) -> web.Response:
    """The door's refusal — no token, no proven session — in MCP's shape. A
    refused ``tools/call`` is filed with the runner under the tool it named,
    as a refused post to ``/tool/{name}`` is; the other methods are not
    attempts at a tool."""
    rid: Any = None
    try:
        rpc = await _read(request)
    except _Refused:
        rpc = None
    if rpc is not None:
        rid = rpc.id
        name = rpc.params.get("name")
        if rpc.method == METHOD_CALL and isinstance(name, str) and name:
            runner.refuse(agent, name, outcome=outcome, error=error)
    return _error(rid, _Refused(ERROR_UNAUTHORIZED, error, status=status))
