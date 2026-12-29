# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""MCP servers as a source of tools for the engine (``docs/mcp.md``).

library.py  — the servers a deployment declares (``_mcp/<name>.yaml``) and their snapshots
person_listings.py — what a server that lists its tools to a person lists to each one, kept a while
entitlements.py — a conversation's tools of such a server: the ones it lists to its person
protocol.py — the least of MCP: tools/list and tools/call over HTTP or stdio, in both eras of the protocol
snapshot.py — a server's tool definitions, pinned and digested
tools.py    — a server's tool as a tool of the engine (``mcp__<server>__<tool>``)
service.py  — the servers connected, checked against their snapshots, called
"""

from crucible.mcp.entitlements import PersonListingEntitlements
from crucible.mcp.library import (
    MCP_DIR,
    TRUST_LEVELS,
    TRUST_TRUSTED,
    TRUST_UNTRUSTED,
    VALUES_FAMILY,
    McpConfigError,
    McpLibrary,
    McpServer,
    server_from_yaml,
    with_values,
)
from crucible.mcp.person_listings import PersonListing
from crucible.mcp.protocol import (
    CALL_TIMEOUT_S,
    CallResult,
    McpClient,
    McpError,
    ToolDefinition,
)
from crucible.mcp.service import CheckReport, McpServers
from crucible.mcp.snapshot import Snapshot
from crucible.mcp.tools import (
    McpTool,
    destructive,
    file_arguments,
    mcp_tool_name,
    requires_confirmation,
    split_tool_name,
)

__all__ = [
    "CALL_TIMEOUT_S",
    "MCP_DIR",
    "TRUST_LEVELS",
    "TRUST_TRUSTED",
    "TRUST_UNTRUSTED",
    "CallResult",
    "McpClient",
    "McpConfigError",
    "McpError",
    "McpLibrary",
    "McpServer",
    "McpServers",
    "McpTool",
    "PersonListing",
    "PersonListingEntitlements",
    "Snapshot",
    "CheckReport",
    "ToolDefinition",
    "VALUES_FAMILY",
    "destructive",
    "file_arguments",
    "mcp_tool_name",
    "requires_confirmation",
    "server_from_yaml",
    "split_tool_name",
    "with_values",
]
