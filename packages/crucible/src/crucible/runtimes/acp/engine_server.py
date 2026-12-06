"""EngineServer: the engine's tools as an MCP server on the ACP connection.

ACP lets a client stand in for an MCP server: the session is told the server's
name and id, and the adapter's requests to it — ``server/discover``,
``tools/list``, ``tools/call`` — arrive as ``mcp_message`` on the connection the
engine already holds. So the engine's typed tools reach the model without a
port, a token or a proof: the connection is the process's, the session is the
conversation's, and a call names which. What a call may do is the
``ToolService``'s to decide, as behind every other door.

This half speaks the same MCP revision as the engine's own MCP client (the
2026-07-28 ``server/discover`` epoch); the version words are the spec's.
"""

import logging
from collections.abc import Mapping
from typing import Any

from acp.schema import McpError, McpErrorResponse, McpResultResponse

from crucible.ports.tool_service import ToolService

logger = logging.getLogger(__name__)

# The name the session knows the engine's server by: a tool is ``mcp__engine__<name>``
# to the model, ``engine: <name>`` in a call's title.
ENGINE_SERVER_NAME = "engine"
# The MCP revision served (the engine's client, crucible.mcp.protocol, calls the
# same one MODERN_VERSION) and the spec's words for the wire.
MCP_VERSION = "2026-07-28"
META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
RESULT_COMPLETE = "complete"
ERROR_UNSUPPORTED_VERSION = -32022
ERROR_METHOD_NOT_FOUND = -32601
ERROR_INVALID_PARAMS = -32602

METHOD_DISCOVER = "server/discover"
METHOD_LIST = "tools/list"
METHOD_CALL = "tools/call"


class EngineServer:
    """The engine's tools for one conversation's session, served over ACP."""

    def __init__(
        self, tools: ToolService, *, agent: str, runtime_session_id: str, server_id: str, version: str = "",
    ) -> None:
        self._tools = tools
        self._agent = agent
        # The conversation whose process this is: "" for a memoryless run,
        # which the service treats as a conversation with no entitlement of
        # its own (the agent's whole allowlist).
        self._runtime_session_id = runtime_session_id
        # The id the session registered the server under; a request naming
        # another is not for this server.
        self.server_id = server_id
        self._version = version

    def _declared(self) -> list[dict[str, Any]]:
        return [
            {"name": tool.name, "description": tool.description, "inputSchema": dict(tool.parameters)}
            for tool in self._tools.declared(self._agent, self._runtime_session_id)
        ]

    async def serve(
        self, method: str, params: Mapping[str, Any],
    ) -> McpResultResponse | McpErrorResponse:
        """Answer one MCP request from the session."""
        if method == METHOD_DISCOVER:
            return McpResultResponse(result={
                "resultType": RESULT_COMPLETE,
                "supportedVersions": [MCP_VERSION],
                "ttlMs": 0,
                "cacheScope": "private",
                "capabilities": {"tools": {}},
                "_meta": {META_SERVER_INFO: {"name": ENGINE_SERVER_NAME, "version": self._version}},
            })
        meta = params.get("_meta") or {}
        requested = meta.get(META_PROTOCOL_VERSION) if isinstance(meta, Mapping) else None
        if requested != MCP_VERSION:
            return McpErrorResponse(error=McpError(
                code=ERROR_UNSUPPORTED_VERSION, message="Unsupported MCP protocol version",
                data={"supported": [MCP_VERSION], "requested": requested},
            ))
        if method == METHOD_LIST:
            return McpResultResponse(result={"resultType": RESULT_COMPLETE, "tools": self._declared()})
        if method == METHOD_CALL:
            return await self._call(params)
        return McpErrorResponse(error=McpError(code=ERROR_METHOD_NOT_FOUND, message=f"Unknown MCP method {method}"))

    async def _call(self, params: Mapping[str, Any]) -> McpResultResponse | McpErrorResponse:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return McpErrorResponse(error=McpError(code=ERROR_INVALID_PARAMS, message="tools/call names no tool"))
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, Mapping):
            return McpErrorResponse(error=McpError(code=ERROR_INVALID_PARAMS, message="arguments must be an object"))
        answer = await self._tools.call(self._agent, self._runtime_session_id, name, arguments)
        # The answer as the model reads it, in text alone: a client given a
        # structured result reads it instead of the text, not beside it.
        return McpResultResponse(result={
            "resultType": RESULT_COMPLETE,
            "content": [{"type": "text", "text": answer.text}],
            "isError": answer.is_error,
        })
