# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ToolServer: a localhost HTTP door to the engine's tools, the one a runtime's
tool extension posts to and a runtime that speaks MCP is pointed at.

`POST /tool/{name}` with header `X-Tool-Token` (a per-agent secret the engine
minted and handed to that agent's runtime). The token both authenticates the
caller and identifies WHICH agent is calling, so a tool acts as that agent and
a stray local process without the token can't reach the endpoint. `POST /mcp`
is the same door for a model that speaks MCP (``mcp_route``): the same token,
session and proof, the request a JSON-RPC one. `POST /confirm/{name}` is where
the extension holds a call of one of the runtime's own built-in tools that the
agent's profile asks about, until the engine has asked a person (``TOOL_CONFIRM_PATH``).
Bound to 127.0.0.1 only. What
happens once the caller is known — the allowlists, the confirmation, the tool —
is the ``ToolRunner``'s, shared with every other door.

Secrets are deliberately absent. They used to be served from here, and the
reason they are not is the same reason this port binds loopback: loopback is
where the agents' shells are. The broker now runs in its own container beside
the store it opens, and an agent reaches it over mutual TLS.
"""

import logging
from collections.abc import Mapping
from typing import Any

from aiohttp import web

from crucible.constant_time import find_by_secret
from crucible.model_proxy import MODEL_PROXY_PATH, ModelProxy
from crucible.ports.agent.confirmation import BuiltinCall, FileChange
from crucible.ports.connections import ConnectionAccessFactory, acts_for_one_person
from crucible.ports.conversation import ConversationResolver
from crucible.ports.tool_service import (
    OUTCOME_CRASHED,
    OUTCOME_ERROR,
    OUTCOME_NO_SESSION,
    OUTCOME_OK,
    OUTCOME_UNAUTHORIZED,
    OUTCOME_UNKNOWN_TOOL,
    RUNTIME_SESSION_HEADER,
    SESSION_PROOF_HEADER,
    TOOL_CONFIRM_PATH,
    TOOL_MCP_PATH,
    TOOL_TOKEN_HEADER,
    ToolAnswer,
)
from crucible.ports.turn import TurnScopes, connection_credential
from crucible.server_port import bound_port
from crucible.tools import mcp_route
from crucible.tools.proofs import SessionProofBook
from crucible.tools.runner import ToolRunner

logger = logging.getLogger(__name__)


_ORIGIN_HEADER = "Origin"

UNAUTHORIZED_ERROR = "unauthorized"
SESSION_REQUIRED_ERROR = "session required"
SESSION_NOT_PROVEN_ERROR = "session not proven"

# The HTTP status an answer's outcome word maps to; every other refusal is a 403.
_STATUS = {
    OUTCOME_OK: 200,
    OUTCOME_UNKNOWN_TOOL: 404,
    OUTCOME_ERROR: 400,
    OUTCOME_CRASHED: 500,
    OUTCOME_UNAUTHORIZED: 401,
}


def _response(answer: ToolAnswer) -> web.Response:
    if answer.is_error:
        return web.json_response({"error": answer.error}, status=_STATUS.get(answer.outcome, 403))
    body: dict[str, Any] = {"result": answer.result}
    if answer.note:
        body["note"] = answer.note
    return web.json_response(body)


class ToolServer:
    def __init__(
        self,
        runner: ToolRunner,
        *,
        tokens: Mapping[str, str],  # token -> agent name
        host: str = "127.0.0.1",
        port: int = 8422,
        session_proofs: SessionProofBook | None = None,
        model_proxy: ModelProxy | None = None,
        turns: TurnScopes | None = None,
        conversation_resolver: ConversationResolver | None = None,
        connections: ConnectionAccessFactory | None = None,
    ) -> None:
        # Everything past the door: whose call it is settled, the runner takes
        # the allowlists, the confirmation, the tool and the telemetry.
        self._runner = runner
        self._tokens = tokens
        self._host = host
        self._port = port
        # Makes a call's session id a fact rather than a claim: the agent token
        # is shared by every process of that agent, so without this any of them
        # could name another conversation and reach what its turn holds.
        self._proofs = session_proofs
        # Model calls made with a person's own account go through here too,
        # past the same doors as a tool call: the token, the proven session,
        # a turn running on it, and the person the conversation is with. The
        # three beside it are what those doors read; the runner has the same
        # objects for a tool call's.
        self._model_proxy = model_proxy
        self._turns = turns
        self._conversation_resolver = conversation_resolver
        self._connections = connections
        self._app_runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/tool/{name}", self._handle)
        app.router.add_post(TOOL_MCP_PATH, self._mcp)
        app.router.add_post(TOOL_CONFIRM_PATH + "/{name}", self._confirm_builtin)
        if self._model_proxy is not None:
            app.router.add_route("*", MODEL_PROXY_PATH + "/{connection}/{tail:.*}", self._model_call)
        # A caller that hangs up cancels its handler: the runtime's extension
        # closes the connection when the turn is aborted (or gives up on a call
        # at its deadline),
        # and a confirmation still waiting on a person must then be withdrawn
        # rather than run later for a turn that is gone.
        self._app_runner = web.AppRunner(app, handler_cancellation=True)
        await self._app_runner.setup()
        site = web.TCPSite(self._app_runner, self._host, self._port)
        await site.start()
        logger.info(
            "tool server on http://%s:%d, tools: %s",
            self._host,
            self.port,
            ", ".join(self._runner.names),
        )

    @property
    def port(self) -> int:
        """The port the server listens on — the one the system chose, after
        ``start``, when it was built with 0."""
        return bound_port(self._app_runner, self._port)

    async def stop(self) -> None:
        if self._app_runner is not None:
            await self._app_runner.cleanup()
            self._app_runner = None
        if self._model_proxy is not None:
            await self._model_proxy.close()

    def _agent_for_token(self, presented: str) -> str | None:
        return find_by_secret(self._tokens.items(), presented)

    async def _handle(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        agent = self._agent_for_token(request.headers.get(TOOL_TOKEN_HEADER, ""))
        if agent is None:
            return _response(self._runner.refuse("", name, outcome=OUTCOME_UNAUTHORIZED, error=UNAUTHORIZED_ERROR))
        runtime_session_id, refused = self._proven_session(request, agent, f"tool {name}")
        if refused is not None:
            return _response(self._runner.refuse(agent, name, outcome=OUTCOME_NO_SESSION, error=refused))
        try:
            args = await request.json()
        except Exception:
            args = {}
        if not isinstance(args, dict):
            args = {}
        answer = await self._runner.call(
            agent, runtime_session_id, name, args,
            # Approved while the caller was leaving: the connection is closing
            # and the cancellation has not reached this handler yet.
            abandoned=lambda: request.transport is None or request.transport.is_closing(),
        )
        return _response(answer)

    async def _confirm_builtin(self, request: web.Request) -> web.Response:
        """A built-in call the runtime's tool extension holds until a person has
        said whether it may run: the door's checks, then the runner's. A
        caller that hangs up (the turn was stopped) cancels the handler, and
        with it the question."""
        name = request.match_info["name"]
        agent = self._agent_for_token(request.headers.get(TOOL_TOKEN_HEADER, ""))
        if agent is None:
            return _response(ToolAnswer(error=UNAUTHORIZED_ERROR, outcome=OUTCOME_UNAUTHORIZED))
        runtime_session_id, refused = self._proven_session(request, agent, f"built-in {name}")
        if refused is not None:
            return _response(ToolAnswer(error=refused, outcome=OUTCOME_NO_SESSION))
        try:
            body = await request.json()
        except Exception:
            body = {}
        return _response(await self._runner.confirm_builtin(agent, runtime_session_id, described_call(name, body)))

    async def _mcp(self, request: web.Request) -> web.Response:
        """A request from a model that speaks MCP: the door's checks, then the
        route's (``mcp_route``) — and the same word, as for a post, when the
        caller hangs up before an approved call runs."""
        if _ORIGIN_HEADER in request.headers:
            # A runtime's process sends no Origin; a browser always does — a
            # page that rebound its name to this address, say. MCP asks a
            # server to refuse an origin it does not expect, and here none is.
            logger.warning("mcp: a request with Origin %r refused", request.headers[_ORIGIN_HEADER])
            return web.json_response({"error": "origin not allowed"}, status=403)
        agent = self._agent_for_token(request.headers.get(TOOL_TOKEN_HEADER, ""))
        if agent is None:
            return await mcp_route.refuse(
                request, self._runner, agent="", outcome=OUTCOME_UNAUTHORIZED, error=UNAUTHORIZED_ERROR, status=401,
            )
        runtime_session_id, refused = self._proven_session(request, agent, "mcp")
        if refused is not None:
            return await mcp_route.refuse(
                request, self._runner, agent=agent, outcome=OUTCOME_NO_SESSION, error=refused, status=403,
            )
        return await mcp_route.answer(
            request, self._runner, agent=agent, runtime_session_id=runtime_session_id,
            abandoned=lambda: request.transport is None or request.transport.is_closing(),
        )

    def _proven_session(self, request: web.Request, agent: str, what: str) -> tuple[str, str | None]:
        """The session the call names, once proven: "" and no refusal when the
        server keeps no proofs and none was named; a refusal when the server
        does and the call names none, or names one without its proof."""
        runtime_session_id = request.headers.get(RUNTIME_SESSION_HEADER, "")
        if self._proofs is not None and not runtime_session_id:
            # Every process the runtime starts names a session and proves it,
            # a memoryless run included. A call naming none did not come from
            # one — a shell in the agent's container calling the server by
            # hand, with the token it found in the environment.
            logger.warning("%s: agent %s called without a session; refused", what, agent)
            return "", SESSION_REQUIRED_ERROR
        if runtime_session_id and self._proofs is not None:
            if not self._proofs.verify(runtime_session_id, request.headers.get(SESSION_PROOF_HEADER, "")):
                logger.warning("%s: agent %s named session %s without its proof; refused", what, agent, runtime_session_id)
                return "", SESSION_NOT_PROVEN_ERROR
        return runtime_session_id, None

    async def _model_call(self, request: web.Request) -> web.StreamResponse:
        """A model request from a conversation's process, to be signed with the
        person's account: the same doors as a tool call, then the proxy's."""
        assert self._model_proxy is not None
        agent = self._agent_for_token(request.headers.get(TOOL_TOKEN_HEADER, ""))
        if agent is None:
            return web.json_response({"error": UNAUTHORIZED_ERROR}, status=401)
        connection = request.match_info["connection"]
        runtime_session_id, refused = self._proven_session(request, agent, f"model call on {connection}")
        if refused is not None:
            return web.json_response({"error": refused}, status=403)
        turn = self._turns.current(runtime_session_id) if self._turns is not None and runtime_session_id else None
        if turn is None:
            # The model is called within a turn or not at all: a process
            # between turns has nothing to answer, and nobody to spend for.
            logger.warning("model call on %s: agent %s has no turn on session %s; refused", connection, agent, runtime_session_id)
            return web.json_response({"error": "no turn is running"}, status=403)
        if turn.credential != connection_credential(connection):
            # The conversation was entitled to run on that account, or it was
            # not: the flow wrote the turn's credential on its scope, and a
            # process on the platform's key naming an account by hand is
            # refused here, whatever its agent's profile lists.
            logger.warning("model call on %s: agent %s's turn %s does not run on those accounts; refused", connection, agent, turn.turn_id)
            return web.json_response({"error": "this turn does not run on that account"}, status=403)
        conversation = (
            await self._conversation_resolver(agent, runtime_session_id)
            if self._conversation_resolver is not None else None
        )
        if conversation is not None and not acts_for_one_person(turn, direct=conversation.direct):
            # A person's account is spent where the conversation is theirs
            # alone, as every tool that acts as the person holds.
            logger.warning("model call on %s: agent %s's conversation is not one person's; refused", connection, agent)
            return web.json_response({"error": "a person's account is used in their own conversation alone"}, status=403)
        access = (
            self._connections(agent, conversation.user_id, conversation.gateway, turn)
            if self._connections is not None and conversation is not None and conversation.user_id else None
        )
        if access is None:
            logger.warning("model call on %s: agent %s's session %s acts for nobody; refused", connection, agent, runtime_session_id)
            return web.json_response({"error": "this turn acts for nobody whose account could be used"}, status=403)
        return await self._model_proxy.forward(
            request, agent=agent, connection=connection, tail=request.match_info["tail"], access=access, turn=turn,
        )


def described_call(name: str, body: object) -> BuiltinCall:
    """A built-in call as the runtime's tool extension describes it at the
    confirm route; what is not of the expected shape is left out, never
    guessed at — the person is then shown less, the arguments always."""
    described = body if isinstance(body, Mapping) else {}
    args = described.get("args")
    locations = described.get("locations")
    changes = described.get("changes")
    command = described.get("command")
    return BuiltinCall(
        tool=name,
        args=dict(args) if isinstance(args, Mapping) else {},
        locations=tuple(path for path in locations if isinstance(path, str) and path) if isinstance(locations, list) else (),
        changes=tuple(
            FileChange(
                path=change["path"], old=change.get("old") if isinstance(change.get("old"), str) else None,
                new=change["new"],
            )
            for change in (changes if isinstance(changes, list) else [])
            if isinstance(change, Mapping) and isinstance(change.get("path"), str) and isinstance(change.get("new"), str)
        ),
        command=command if isinstance(command, str) else "",
    )
