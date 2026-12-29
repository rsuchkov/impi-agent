# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ACP driver: runs an agent on any runtime that speaks the Agent Client
Protocol over stdio — Claude Code through ``claude-agent-acp`` and Codex
through ``codex-acp``, Antigravity by its own ``agy acp``.

Layers: adapters (what one program needs that the protocol does not say) ->
session (one conversation's turns, over what opens its session — ``opening`` —,
answers what the program asks — ``requests`` — and follows its modes and
commands — ``session_control``) -> runtime (the pool of sessions and the port).
The engine's tools reach the model as an MCP server at the tool server, the
session told where and handed the agent's token and its own proof
(``AcpProfile.tool_door``), and the engine's allowlist answers every permission
the adapter asks (``permissions``).
"""

from crucible.runtimes.acp.adapters import (
    Adapter,
    AntigravityAdapter,
    ClaudeAdapter,
    CodexAdapter,
)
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
from crucible.runtimes.acp.session import AcpSession

__all__ = [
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
    "AntigravityAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "build_acp_profile",
    "narrow_acp_profile",
    "refusals",
    "require_acp_profile",
    "spawn_fingerprint",
]
