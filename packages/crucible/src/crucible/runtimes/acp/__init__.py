"""ACP driver: runs an agent on any runtime that speaks the Agent Client
Protocol over stdio — Claude Code through ``claude-agent-acp`` and Codex
through ``codex-acp`` today.

Layers: adapters (what one program needs that the protocol does not say) ->
session (one conversation's ACP session: the handshake,
the prompt, the adapter's questions answered) -> runtime (the pool of sessions
and the port). The engine's tools reach the model as an MCP server at the tool
server, the session told where and handed the agent's token and its own proof
(``AcpProfile.tool_door``), and the engine's allowlist answers every
permission the adapter asks (``permissions``).
"""

from crucible.runtimes.acp.adapters import Adapter, ClaudeAdapter, CodexAdapter
from crucible.runtimes.acp.errors import (
    AcpError,
    AcpProcessError,
    AcpProtocolError,
    AcpSlashCommandRefused,
    AcpStalled,
    AcpTimeout,
    AcpUnavailable,
)
from crucible.runtimes.acp.events import AcpResult
from crucible.runtimes.acp.profiles import (
    AcpProfile,
    build_acp_profile,
    narrow_acp_profile,
    refusals,
    require_acp_profile,
    spawn_fingerprint,
)
from crucible.runtimes.acp.runtime import AcpRuntime
from crucible.runtimes.acp.session import SESSION_MAP_FILE, AcpSession

__all__ = [
    "SESSION_MAP_FILE",
    "AcpError",
    "AcpProcessError",
    "AcpProfile",
    "AcpProtocolError",
    "AcpResult",
    "AcpRuntime",
    "AcpSession",
    "AcpSlashCommandRefused",
    "AcpStalled",
    "AcpTimeout",
    "AcpUnavailable",
    "Adapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "build_acp_profile",
    "narrow_acp_profile",
    "refusals",
    "require_acp_profile",
    "spawn_fingerprint",
]
