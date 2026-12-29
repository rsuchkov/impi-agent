# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The words of a call to the engine's typed tools, shared by the doors it comes
through and the runtime drivers that point a process at one.

A tool call comes to the engine through a door — the HTTP tool server a
runtime's extension posts to, or its MCP route a runtime's model speaks MCP
with — and whichever door it is, what happens next is the same and lives in
the tool layer (``crucible.tools.runner``): the agent's allowlist, the
conversation's, the gateway's capabilities, the confirmation a tool declares,
the tool itself, the notes put beside its result. Here are the words both
sides read: how a call ended (``OUTCOME_*``), a tool as a process is shown it
(``DeclaredTool``), an answer as the model reads it (``ToolAnswer``), and the
door as a driver hands it to its runtime (``ToolDoor`` and the headers a
process presents, the routes), which the door reads the same.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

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
OUTCOME_ANSWERS_REFUSED = "answers_refused"  # the application's no to what a person chose on the card
OUTCOME_CALL_REFUSED = "call_refused"  # an application's call policy refused the call before it ran
OUTCOME_RESULT_REFUSED = "result_refused"  # an application's call policy kept the result from the model; the call ran
OUTCOME_DENIED = "denied"  # a person said no
OUTCOME_UNANSWERED = "unanswered"  # nobody answered the card in time
OUTCOME_NO_APPROVER = "no_approver"  # nobody to ask
OUTCOME_NOBODY_WAITS = "nobody_waits"  # nobody waits in the turn, so nobody was asked
OUTCOME_ABANDONED = "abandoned"  # approved, but the caller had gone
OUTCOME_ERROR = "error"  # the tool refused (``ToolError``)
OUTCOME_CRASHED = "crashed"  # the tool raised
OUTCOME_NOT_READ_ONLY = "not_read_only"  # a tool's own call of a tool that is not ``read_only``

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
# The route a runtime's tool extension asks at, past the same three, whether a
# call of one of the runtime's own built-in tools may run: ``<path>/<tool>``,
# the call described in the body (``BuiltinCall``'s fields: ``args``,
# ``locations``, ``changes`` of ``path``/``old``/``new``, ``command``). A yes
# is a 200; anything else the refusal the model reads, as a call's is.
TOOL_CONFIRM_PATH = "/confirm"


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
    # Whether ``result`` is the engine's wrapping of text other people wrote —
    # ``{"untrusted": True, "note": …, "data": …}`` — so a caller that unwraps
    # it knows what it holds without reading keys a tool's own result may have.
    untrusted: bool = False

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
