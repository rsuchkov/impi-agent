"""ToolService: the engine's typed tools, as a runtime driver reaches them for
one conversation.

A tool call comes to the engine through some door — the HTTP tool server a
runtime's extension posts to or its model speaks MCP with, the engine's own
door for a turn it started — and whichever door it is, what happens next is
the same: the agent's allowlist, the conversation's, the gateway's
capabilities, the confirmation a tool declares, the tool itself, the notes
put beside its result. That is this port. A door identifies the caller —
which agent, which conversation — in its own way and hands the rest to a
``ToolService``; the implementation lives in the tool layer
(``crucible.tools``).

The HTTP door's words are here too (``ToolDoor``): a driver that hands its
runtime the door — as an MCP server the runtime is told about, say — names
where it is and what a process presents at it, and the door reads the same.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

# How a call ended, as the engine files it (telemetry's ``ToolCalled.outcome``,
# a door's status): a closed set. The first two are a door's own findings — the
# caller could not be placed — and never reach the service.
OUTCOME_UNAUTHORIZED = "unauthorized"  # no agent's token presented
OUTCOME_NO_SESSION = "no_session"  # no session named, or one without its proof
OUTCOME_OK = "ok"
OUTCOME_UNKNOWN_TOOL = "unknown_tool"  # no tool of that name
OUTCOME_NOT_ALLOWED = "not_allowed"  # the agent does not have it
OUTCOME_NOT_IN_CONVERSATION = "not_in_conversation"  # the agent has it, this conversation was not given it
OUTCOME_NOT_THROUGH_GATEWAY = "not_through_gateway"  # the conversation's gateway lacks what the tool needs
OUTCOME_UNCONFIRMABLE = "unconfirmable"  # a confirmed tool with no gate to ask
OUTCOME_CANNOT_RUN = "cannot_run"  # the tool's own word: impossible as asked
OUTCOME_NOT_ASKED = "not_asked"  # the gate's refusal: nobody was asked
OUTCOME_DENIED = "denied"  # a person said no
OUTCOME_UNANSWERED = "unanswered"  # nobody answered the card in time
OUTCOME_NO_APPROVER = "no_approver"  # nobody to ask
OUTCOME_ABANDONED = "abandoned"  # approved, but the caller had gone
OUTCOME_ERROR = "error"  # the tool refused (``ToolError``)
OUTCOME_CRASHED = "crashed"  # the tool raised

# The HTTP door (``crucible.tools.server``), as a runtime process presents
# itself at it: the agent's token, which says which agent calls; the session
# the call is for, the conversation's ``runtime_session_id`` byte for byte;
# and the proof issued for that session when its process was started, which
# makes the session a fact rather than a claim. ``TOOL_MCP_PATH`` is the route a
# runtime that speaks MCP is pointed at, past the same three.
TOOL_TOKEN_HEADER = "X-Tool-Token"
RUNTIME_SESSION_HEADER = "X-Runtime-Session"
SESSION_PROOF_HEADER = "X-Session-Proof"
TOOL_MCP_PATH = "/mcp"


@dataclass(frozen=True)
class ToolDoor:
    """The HTTP door as one agent's processes reach it: where the tool server
    is and the agent's token. A process adds its session and the proof issued
    for it (``headers``); the token is left out of the repr, which a log line
    may carry."""

    url: str  # the tool server's base, http://127.0.0.1:<port>
    token: str = field(repr=False)

    @property
    def mcp_url(self) -> str:
        return self.url.rstrip("/") + TOOL_MCP_PATH

    def headers(self, runtime_session_id: str, proof: str = "") -> dict[str, str]:
        """What a process presents with every request: the token, the session,
        and its proof — left out when the engine issues none."""
        presented = {TOOL_TOKEN_HEADER: self.token, RUNTIME_SESSION_HEADER: runtime_session_id}
        if proof:
            presented[SESSION_PROOF_HEADER] = proof
        return presented


@dataclass(frozen=True)
class DeclaredTool:
    """One tool as the conversation's process is shown it: the description
    already carries the engine's notes (a tool that speaks to the user, one
    that returns what strangers wrote)."""

    name: str
    description: str
    parameters: Mapping[str, Any]  # JSON Schema of the arguments
    destructive: bool = True


@dataclass(frozen=True)
class ToolAnswer:
    """What a call came to. Either the tool's result — JSON-serialisable, already
    wrapped the way the engine wraps it (``{"untrusted": …}`` for text other
    people wrote) — with the note the engine puts beside it, or the error the
    model reads. ``outcome`` says how it ended, one of the ``OUTCOME_*`` words."""

    result: Any = None
    note: str = ""
    error: str = ""
    outcome: str = OUTCOME_OK

    @property
    def is_error(self) -> bool:
        return self.outcome != OUTCOME_OK

    @property
    def text(self) -> str:
        """The answer as the model reads it, one rendering for every door: the
        result as JSON with the note after it, or ``tool error: …``."""
        if self.is_error:
            return f"tool error: {self.error}"
        rendered = json.dumps(self.result, ensure_ascii=False)
        return f"{rendered}\n\n{self.note}" if self.note else rendered


class ToolService(Protocol):
    """The engine's tools for a conversation, behind whatever door the call
    came through. ``agent`` and ``runtime_session_id`` are the door's findings
    about the caller — believed here, so a door must have proven them."""

    def declared(self, agent: str, runtime_session_id: str) -> Sequence[DeclaredTool]:
        """What the conversation's process may call right now: the
        conversation's own set when it was given one, else its agent's."""
        ...

    async def call(
        self, agent: str, runtime_session_id: str, name: str, args: Mapping[str, Any],
    ) -> ToolAnswer:
        """Run ``name`` with ``args`` for the conversation, through every door the
        engine keeps — or say why not. Never raises for a tool's failure: that
        is an answer the model reads."""
        ...
