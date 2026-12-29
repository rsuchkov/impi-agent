# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tool layer: typed tools an agent calls through its runtime.

:class:`ToolRunner` runs a call against live engine state (registry, the
calling agent's chat-admin client, the gate); a runtime reaches it through the
door :class:`ToolServer` keeps — the HTTP receiver a runtime's tool extension
posts to, and the MCP route a runtime's model speaks MCP with
(``crucible.tools.mcp_route``). No python process
is spawned per call, and tools never import a platform SDK — they depend only
on ports.
"""

from crucible.tools.base import Describing, Tool, ToolContext, ToolError
from crucible.tools.proofs import SessionProofBook
from crucible.tools.registry import ToolRegistry, build_registry, tool
from crucible.tools.runner import ToolRunner
from crucible.tools.server import ToolServer
from crucible.tools.wiring import ToolWiring

__all__ = [
    "Describing",
    "SessionProofBook",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolRegistry",
    "ToolRunner",
    "ToolServer",
    "ToolWiring",
    "build_registry",
    "tool",
]
