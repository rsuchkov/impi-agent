"""Tool layer: typed tools an agent calls through its runtime.

:class:`ToolRunner` runs a call against live engine state (registry, the
calling agent's chat-admin client, the gate) and is the ``ToolService`` port's
implementation; a runtime reaches it through a door of its own —
:class:`ToolServer`, the HTTP receiver a runtime's tool extension posts to, or a
driver answering for the engine on the runtime's connection. No python process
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
