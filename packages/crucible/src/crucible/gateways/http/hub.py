# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""HttpHub: a request/turn API over the engine, for a program that cannot hold
a socket open.

The ws gateway gives a service one long-lived connection; a client that lives
in a browser behind someone else's server, or spreads over several nodes, needs
short independent calls instead: post a message, poll the turn's events, answer
a card, come back after a reload and find the turn still running. The hub
serves exactly that, for every agent registered on it, and leaves to the
application what it alone knows — who the caller is (``CallerAuthenticator``)
and whether to keep a transcript of its own.

The contract (``docs/http-gateway.md``) is additive: a client ignores event
types and fields it does not know.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from aiohttp import web
from aiohttp.typedefs import Middleware

from crucible.answer_shape import shaped_or_none
from crucible.approvals import APPROVAL_KEY, ApprovalOutcome
from crucible.attachments import AttachmentStore
from crucible.gateways.controls import (
    REFUSED_NOT_AVAILABLE,
    REFUSED_NOT_FOUND,
    REFUSED_VALIDATION,
    ControlRefused,
    answer_control,
    control_value,
)
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.http.auth import Caller, CallerAuthenticator, Refusal
from crucible.gateways.http.client import HttpChatClient
from crucible.gateways.http.turns import (
    HttpTurns,
    JoinedMessage,
    Turn,
    TurnInProgress,
)
from crucible.gateways.journal import (
    EV_ACTIONS_RETIRED,
    EV_MESSAGE_JOINED,
    EV_MESSAGE_READ,
    EV_SESSION_MODES,
    STARTED_BY_ENGINE,
    STATUS_RUNNING,
    answer_of,
    wire_action,
    wire_card,
    wire_modes,
)
from crucible.gateways.working_dir import (
    CWD_NOT_ALLOWED,
    ConversationFolders,
    WorkingDirRefused,
)
from crucible.gateways.ws.events import files_error, frame_files
from crucible.ports.admission import ClickNotAdmitted, ClickOrigin
from crucible.ports.agent.runtime import RuntimeControl
from crucible.ports.agent.session_control import (
    MODE_REFUSED_BY_RUNTIME,
    MODE_REFUSED_NO_SESSION,
    MODE_REFUSED_OFF,
    MODE_REFUSED_UNKNOWN,
    ModeRefused,
    ModeSetter,
)
from crucible.ports.chat.directory import AgentDirectory
from crucible.ports.chat.flow import (
    Joined,
    StoppableSink,
    TrackedSink,
    TurnJoiner,
    TurnOutcome,
    TurnStop,
)
from crucible.ports.chat.gateway import GATEWAY_HTTP
from crucible.ports.chat.interactions import actions_from_json, approval_card_from_json
from crucible.ports.chat.keying import ConversationKey, PlatformKey
from crucible.ports.chat.types import (
    ACTION_BUTTON,
    KIND_DM,
    Action,
    ConversationRef,
    IncomingMessage,
)
from crucible.ports.conversation import EngineTurnsSince
from crucible.ports.engine_turn import (
    ConversationBusy,
    DispatchError,
    TurnRequest,
    TurnResult,
    requested_message,
    requested_result,
)
from crucible.ports.traces import decode_calls
from crucible.ports.turn import TurnScope
from crucible.server_port import bound_port

logger = logging.getLogger(__name__)

API_VERSION = "1.0"
_VERSION_HEADER = "X-Engine-Api-Version"
_CLIENT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
MAX_TEXT = 32_000
# What a request may weigh with no attachment store to size it by: text and a
# little more. With a store, the cap follows ATTACHMENT_MAX_MB (base64 is 4/3
# of the bytes) with room for a few files.
_TEXT_ONLY_BODY_BYTES = 1024 * 1024
_FILES_PER_BODY = 4
_SEP = ":"


# One of the application's own say in readiness: None when it may take
# requests, else why not — a short reason, which the response carries. It
# answers rather than raises; one that raises counts as a "no".
ReadinessProbe = Callable[[], Awaitable[str | None]]
# How long one probe may take before it counts as a "no": a probe that hangs
# reads as a pod that is not ready, never as a hub that stops answering.
READINESS_PROBE_TIMEOUT_S = 2.0


# The status a control's refused answer is told with.
_REFUSED_STATUS = {REFUSED_NOT_FOUND: 404, REFUSED_NOT_AVAILABLE: 409, REFUSED_VALIDATION: 422}
# The status a mode not set is answered with, by why (``ModeRefused.code``).
_MODE_REFUSED_STATUS = {
    MODE_REFUSED_OFF: 409, MODE_REFUSED_NO_SESSION: 409, MODE_REFUSED_UNKNOWN: 422, MODE_REFUSED_BY_RUNTIME: 502,
}


def _expired(expires_at: str) -> bool:
    """Whether a card's ``expires_at`` (ISO-8601 UTC) is past; an unreadable or
    absent one is not an expiry."""
    if not expires_at:
        return False
    try:
        until = datetime.fromisoformat(expires_at)
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until <= datetime.now(timezone.utc)


def _conversation_key(caller: Caller, conversation_id: str) -> str:
    """The engine-side conversation: realm-namespaced, like a ws service's."""
    return f"{caller.realm}{_SEP}{conversation_id}"


def _card_answers(body: dict) -> dict[str, object] | None:
    """The answers to a confirmation card's fields an action carries
    (``answers``, field name to answer), None when it carries none."""
    answers = body.get("answers")
    if answers is None:
        return None
    if not isinstance(answers, dict):
        raise Refusal(422, "validation", "`answers` must be an object of field names to answers")
    return answers


def _click_origin(caller: Caller, conversation: str, action_id: str) -> ClickOrigin:
    """The caller's click as the admission is asked about it: the caller, the
    conversation (its engine-side key) and the control."""
    return ClickOrigin(
        user_id=caller.user_id, gateway=GATEWAY_HTTP, username=caller.username,
        channel_id=conversation, action_id=action_id,
    )


def _not_admitted_refusal(refused: ClickNotAdmitted) -> Refusal:
    """A click the admission did not admit, in the hub's refusal shape: 403,
    the verdict's code and sentence, and its link for the caller alone."""
    verdict = refused.verdict
    extra = {"link": verdict.link, "label": verdict.label} if verdict.link else {}
    return Refusal(403, verdict.code, verdict.text, **extra)


async def _probe_reason(probe: ReadinessProbe) -> str | None:
    """A probe's reason, or a reason of its own when it raised or hung. What it
    raised is logged, not answered: a readiness response is no place for an
    exception's text."""
    name = getattr(probe, "__name__", "readiness probe")
    try:
        return await asyncio.wait_for(probe(), READINESS_PROBE_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("readiness: %s took over %.0fs", name, READINESS_PROBE_TIMEOUT_S)
        return f"{name}: timed out"
    except Exception:
        logger.warning("readiness: %s failed", name, exc_info=True)
        return f"{name}: failed"


class HttpHub:
    def __init__(
        self,
        host: str,
        port: int,
        callers: CallerAuthenticator,
        *,
        turns: HttpTurns | None = None,
        directory: AgentDirectory | None = None,
        attachments: AttachmentStore | None = None,
        dispatcher: GatewayDispatcher | None = None,
        control: RuntimeControl | None = None,
        max_wait_s: float = 8.0,
        routes: Sequence[web.RouteDef] = (),
        middlewares: Sequence[Middleware] = (),
        readiness_probes: Sequence[ReadinessProbe] = (),
        engine_turns: EngineTurnsSince | None = None,
        keying: ConversationKey | None = None,
        join_running_turns: bool = False,
    ) -> None:
        self._host = host
        self._port = port
        self._callers = callers
        self._keying: ConversationKey = keying or PlatformKey()  # the conversation a file belongs to
        # Shared with the agents' chat clients and handed to their flows as the
        # tracer: one object knows every running turn on this gateway.
        self.turns = turns or HttpTurns()
        self._directory = directory
        self._attachments = attachments
        self._dispatcher = dispatcher
        self._control = control
        # Whether a message into a conversation with a turn running is put to
        # that turn (the sink's ``steer``) rather than refused with 409; the
        # watchers that tell a journal when the model read such a message.
        self._join_running_turns = join_running_turns
        self._watching: set[asyncio.Task[None]] = set()
        # Every waiting poll holds a connection (and, behind a proxy, one of its
        # workers), so the wait is capped here whatever the client asks for.
        self._max_wait_s = max_wait_s
        self._agents: dict[str, tuple[TrackedSink, HttpChatClient]] = {}
        self._max_body = (
            int(attachments.max_bytes * 4 / 3) * _FILES_PER_BODY + _TEXT_ONLY_BODY_BYTES
            if attachments is not None
            else _TEXT_ONLY_BODY_BYTES
        )
        # An application's own routes, on this port: the contract's envelope and
        # version header apply to them too, and `caller()`/`conversation_key()`
        # give them what the hub's handlers have. (Users pinned to a pod by a
        # consistent hash of one ip:port must find the application's routes on
        # the same port as the engine's.)
        self._routes = list(routes)
        self._middlewares = list(middlewares)
        # The application's say in /readyz: what it cannot serve without (its
        # own store, say). Whether a dependency belongs here is its choice — a
        # pod taken out of rotation moves its users, which a store outage
        # every pod shares does not cure.
        self._readiness_probes = list(readiness_probes)
        # Where `startedSince` is answered from: the conversations the engine
        # started a turn in by itself, from the session inventory
        # (``crucible.conversation_files.engine_turns_lookup``). None = the
        # listing is not offered.
        self._engine_turns = engine_turns
        self._settling: set[asyncio.Task[TurnOutcome]] = set()
        self._folders = ConversationFolders()
        self._runner: web.AppRunner | None = None
        self._started = False
        self._draining = False

    def register_agent(self, agent: str, sink: TrackedSink, chat: HttpChatClient) -> None:
        """Called by the gateway factory for every agent living on this hub."""
        self._agents[agent] = (sink, chat)

    def serves(self, agent: str) -> bool:
        """Whether this agent's conversations live on this hub — where a
        composition root decides which dispatcher an engine-started turn for
        the agent goes through."""
        return agent in self._agents

    # -- TurnDispatcher: a turn the engine starts on this gateway ---------------

    async def run_turn(self, request: TurnRequest) -> TurnResult:
        """Open a turn in the request's conversation the way a caller's message
        would — a journal the client reads, `activeTurn` while it runs — and
        answer with how it ended and what it said (out of the journal, which
        is this gateway's record of it either way). ``conversation_id`` is the
        engine's key (realm-namespaced, as ``conversation_key`` spells it); the
        turn belongs to ``user_id`` in that realm, who is the one to read its
        journal."""
        entry = self._agents.get(request.agent)
        if entry is None:
            raise DispatchError(f"agent {request.agent!r} is not on this gateway")
        if self._draining:
            raise DispatchError("this engine is shutting down")
        sink, chat = entry
        realm, _, _ = request.conversation_id.partition(_SEP)
        self._sweep()
        try:
            turn, created = self.turns.start(
                agent=request.agent, conversation=request.conversation_id,
                owner=f"{realm}/{request.user_id}", client_message_id=request.message_id,
                started_by=STARTED_BY_ENGINE,
            )
        except TurnInProgress as exc:
            raise ConversationBusy("the conversation already has a turn running") from exc
        if not created:
            raise DispatchError(f"a turn for message {request.message_id!r} was already started")
        await self.turns.replay_owed(turn)
        message = requested_message(
            request,
            ConversationRef(
                channel_id=request.conversation_id, conversation_id=request.conversation_id,
                message_id=f"{realm}{_SEP}{request.message_id}", thread_root_id="",
            ),
            turn=TurnScope(turn_id=turn.id),
        )
        message = replace(message, is_dm=True, timestamp=datetime.now(timezone.utc))
        try:
            outcome = sink.submit_tracked(message, chat)
        except Exception:
            self.turns.abandon(turn)
            raise
        ended = await self._settle(turn, outcome)
        text = answer_of(turn.journal)
        data = shaped_or_none(text, request.output_schema)
        return requested_result(ended, message, text=text, data=data)

    # -- for an application's own routes ----------------------------------------

    @property
    def max_body(self) -> int:
        """The request-body cap the hub was built with, in bytes."""
        return self._max_body

    @staticmethod
    def conversation_key(caller: Caller, conversation_id: str) -> str:
        """The engine-side key of a caller's conversation — what `HttpTurns`
        and the session store know it by."""
        return _conversation_key(caller, conversation_id)

    @staticmethod
    def refuse(status: int, code: str, message: str, **extra: Any) -> Refusal:
        """The exception a route raises to answer in the hub's error envelope."""
        return Refusal(status, code, message, **extra)

    # -- draining ---------------------------------------------------------------

    def drain(self) -> None:
        """Stop taking new messages (503 `draining`; polls, answers and cancels
        still work) and report not ready, so a load balancer moves new users
        elsewhere while the turns already running here finish."""
        self._draining = True
        logger.info("http hub draining: no new turns")

    @property
    def draining(self) -> bool:
        return self._draining

    async def idle(self, timeout: float) -> bool:
        """Wait until no turn runs on this hub; False if some still do after
        ``timeout`` seconds."""
        try:
            await asyncio.wait_for(self.turns.idle.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        return True

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        self._draining = False  # a hub started again takes messages again
        app = web.Application(
            middlewares=[self._envelope, *self._middlewares], client_max_size=self._max_body
        )
        app.router.add_get("/healthz", self._healthz)
        app.router.add_get("/readyz", self._readyz)
        app.router.add_get("/stats", self._stats)
        app.router.add_get("/v1/agents", self._list_agents)
        app.router.add_post("/v1/agents/{agent}/conversations/{conversation}/messages", self._post_message)
        app.router.add_get("/v1/agents/{agent}/conversations", self._list_conversations)
        app.router.add_get("/v1/agents/{agent}/conversations/{conversation}", self._get_conversation)
        app.router.add_post("/v1/agents/{agent}/conversations/{conversation}/cancel", self._cancel)
        app.router.add_post("/v1/agents/{agent}/conversations/{conversation}/mode", self._set_mode)
        app.router.add_post("/v1/agents/{agent}/conversations/{conversation}/actions", self._conversation_action)
        app.router.add_get("/v1/turns/{turn}/events", self._events)
        app.router.add_get("/v1/traces/{token}", self._trace)
        app.router.add_post("/v1/turns/{turn}/actions", self._action)
        app.add_routes(self._routes)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, self._host, self._port).start()
        self._started = True
        logger.info(
            "http hub on http://%s:%d/v1 (%d agent(s))", self._host, self.port, len(self._agents)
        )

    @property
    def port(self) -> int:
        """The port the hub listens on — the one the system chose, after
        ``start``, when it was built with 0."""
        return bound_port(self._runner, self._port)

    async def stop(self) -> None:
        self._started = False
        for task in list(self._settling):
            task.cancel()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # -- plumbing -------------------------------------------------------------

    @web.middleware
    async def _envelope(self, request: web.Request, handler) -> web.StreamResponse:
        """One shape for every error, the version on every answer."""
        try:
            response = await handler(request)
        except Refusal as exc:
            # The hub's own refusals and an authenticator's CallerRefused alike.
            response = web.json_response(
                {"error": {"code": exc.code, "message": str(exc)}, **exc.extra}, status=exc.status
            )
        except web.HTTPRequestEntityTooLarge:
            response = web.json_response(
                {"error": {"code": "too_large",
                           "message": f"the request body may not exceed {self._max_body} bytes"}},
                status=413,
            )
        except web.HTTPException as exc:
            # aiohttp's own answers (an unknown route, a wrong method) still say
            # which API they come from.
            exc.headers[_VERSION_HEADER] = API_VERSION
            raise
        except Exception:
            logger.exception("http hub: %s %s failed", request.method, request.path)
            response = web.json_response(
                {"error": {"code": "internal", "message": "the engine could not handle this"}},
                status=500,
            )
        response.headers[_VERSION_HEADER] = API_VERSION
        return response

    async def caller(self, request: web.Request, body: dict[str, Any] | None) -> Caller:
        caller = await self._callers.authenticate(request, body)
        if caller is None:
            raise Refusal(401, "unauthorized", "the request carries no accepted credentials")
        return caller

    async def body(self, request: web.Request) -> dict[str, Any]:
        # Nothing of a stranger's is parsed: no credentials at all is answered
        # before the body is read. (Whether they are GOOD credentials is the
        # authenticator's call, made after parsing — a credential may travel in
        # the body.)
        if not request.headers.get("Authorization", "").strip():
            raise Refusal(401, "unauthorized", "the request carries no credentials")
        try:
            data = await request.json()
        except ValueError as exc:
            raise Refusal(422, "validation", "the body is not valid JSON") from exc
        if not isinstance(data, dict):
            raise Refusal(422, "validation", "the body must be a JSON object")
        return data

    def _agent(self, request: web.Request, caller: Caller) -> tuple[str, TrackedSink, HttpChatClient]:
        agent = request.match_info["agent"]
        entry = self._agents.get(agent)
        if entry is None or (caller.agents is not None and agent not in caller.agents):
            raise Refusal(403, "forbidden", f"no agent {agent!r} for this caller")
        return agent, entry[0], entry[1]

    def _owned_turn(self, request: web.Request, caller: Caller) -> Turn:
        turn = self.turns.get(request.match_info["turn"])
        if turn is None or turn.owner != caller.owner:
            raise Refusal(404, "not_found", "no such turn")
        return turn

    def _wait(self, request: web.Request) -> float:
        raw = request.query.get("wait", "0")
        try:
            wait = float(raw)
        except ValueError as exc:
            raise Refusal(422, "validation", "`wait` must be a number of seconds") from exc
        return max(0.0, min(wait, self._max_wait_s))

    @staticmethod
    def _after(request: web.Request) -> int:
        raw = request.query.get("after", "0")
        try:
            return max(0, int(raw))
        except ValueError as exc:
            raise Refusal(422, "validation", "`after` must be an integer") from exc

    # -- handlers -------------------------------------------------------------

    async def _healthz(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _readyz(self, request: web.Request) -> web.Response:
        """Ready means able to take a request — not idle. A full runtime pool is
        a busy pod, not a broken one: a new turn waits for a slot or evicts an
        idle session, and a load balancer that took the pod out would move its
        users away from the turns running on it. Load is on /stats."""
        if not self._started:
            return web.json_response({"ready": False, "reason": "starting"}, status=503)
        if self._draining:
            return web.json_response({"ready": False, "reason": "draining"}, status=503)
        for probe in self._readiness_probes:
            reason = await _probe_reason(probe)
            if reason is not None:
                return web.json_response({"ready": False, "reason": reason}, status=503)
        return web.json_response({"ready": True})

    async def _stats(self, request: web.Request) -> web.Response:
        """How loaded this hub is, for whoever scales or watches it: the
        runtime's slots and the turns in flight here."""
        runtime = self._control.stats().__dict__ if self._control is not None else None
        return web.json_response({"runtime": runtime, "turns": {"active": self.turns.active_count()}})

    async def _list_agents(self, request: web.Request) -> web.Response:
        caller = await self.caller(request, None)
        infos = {a.name: a for a in self._directory.list_agents()} if self._directory else {}
        agents = [
            {"name": name, "role": infos[name].role if name in infos else "",
             "description": infos[name].description if name in infos else ""}
            for name in sorted(self._agents)
            if caller.agents is None or name in caller.agents
        ]
        return web.json_response({"agents": agents})

    async def _post_message(self, request: web.Request) -> web.Response:
        body = await self.body(request)
        caller = await self.caller(request, body)
        agent, sink, chat = self._agent(request, caller)
        conversation_id = request.match_info["conversation"]
        client_message_id = str(body.get("clientMessageId") or "")
        if not _CLIENT_ID.match(client_message_id):
            raise Refusal(422, "validation", "`clientMessageId` is required: 1-128 url-safe characters")
        conversation = self.conversation_key(caller, conversation_id)
        # Draining refuses NEW turns. The retry of a message this hub already
        # answered is not one: it gets its turn id back, as it would have
        # without the drain, so the client follows the turn here instead of
        # starting it again elsewhere.
        if self._draining and self.turns.known(conversation, client_message_id) is None:
            raise Refusal(503, "draining", "this engine is shutting down; send the message elsewhere")
        text = body.get("text")
        if not isinstance(text, str) or len(text) > MAX_TEXT:
            raise Refusal(422, "validation", f"`text` must be a string of at most {MAX_TEXT} characters")
        files_problem = files_error(body)
        if files_problem is not None:
            raise Refusal(422, "validation", files_problem)
        try:
            files = frame_files(body)
        except ValueError as exc:
            raise Refusal(422, "validation", str(exc)) from exc
        if not text.strip() and not files:
            raise Refusal(422, "validation", "`text` must not be empty unless files are attached")
        folder = self._folder(caller, agent, self.conversation_key(caller, conversation_id), body.get("cwd"))

        self._sweep()
        if (running := self.turns.active(conversation)) is not None and \
                running.client_message_id != client_message_id:
            if any(j.client_message_id == client_message_id for j in running.joined):
                return web.json_response({"turnId": running.id, "conversationId": conversation_id, "joined": True})
            if not self._join_running_turns or running.owner != caller.owner or not isinstance(sink, TurnJoiner):
                raise Refusal(
                    409, "turn_in_progress", "this conversation already has a turn running",
                    turnId=running.id,
                )
            if files:
                raise Refusal(422, "validation", "a message with files cannot join a running turn; wait for it to finish")
            if running.calls.awaiting is not None:
                # The model reads what joins only after the call it waits on is
                # answered: the person is asked to answer the card first.
                raise Refusal(
                    409, "awaiting_person", "the turn waits on your answer to its card; answer it first",
                    turnId=running.id,
                )
            return await self._join(running, conversation_id, client_message_id, caller, sink, chat, text, folder)
        message = IncomingMessage(
            ref=ConversationRef(
                channel_id=conversation, conversation_id=conversation,
                # Namespaced like the conversation, so the store's dedup of a
                # replayed id cannot collide across realms.
                message_id=f"{caller.realm}{_SEP}{client_message_id}", thread_root_id="",
            ),
            text=text,
            user_id=caller.user_id,
            username=caller.username or caller.user_id,
            kind=KIND_DM,
            is_dm=True,
            mentioned=True,
            gateway=GATEWAY_HTTP,
            cwd=folder,
        )
        # Saved before the turn exists — a failure here must leave no turn behind
        # that is active and will never finish — under the conversation as the
        # application keys it, where a tool's files directory is.
        stored = ()
        if files and self._attachments is not None:
            stored = await self._attachments.save_many(agent, self._keying.key(agent, message), files)
        # Checked again past the only await above: a drain that began while the
        # files were saved must not be followed by a turn `idle()` never saw.
        if self._draining and self.turns.known(conversation, client_message_id) is None:
            raise Refusal(503, "draining", "this engine is shutting down; send the message elsewhere")
        try:
            turn, created = self.turns.start(
                agent=agent, conversation=conversation, owner=caller.owner,
                client_message_id=client_message_id,
            )
        except TurnInProgress as exc:  # another request of this conversation won the race
            raise Refusal(
                409, "turn_in_progress", "this conversation already has a turn running",
                turnId=exc.turn_id,
            ) from exc
        if created:
            await self.turns.replay_owed(turn)
        answer = {"turnId": turn.id, "conversationId": conversation_id, "cursor": 0}
        if not created:
            return web.json_response(answer, status=200)  # the retry of a message we have

        message = replace(
            message,
            # When the hub accepted it: the speaker line's time is how the
            # model knows what "now" is.
            timestamp=datetime.now(timezone.utc),
            # The hub's turn id travels on the scope: a flow or a tool that keeps
            # a transcript of its own then shares a key with the journal. Fresh
            # flags: `replace` would hand the authenticator's own set to the
            # turn, and a flag a tool left would then outlive it.
            turn=replace(caller.turn, turn_id=turn.id, flags=set()) if caller.turn is not None
            else TurnScope(turn_id=turn.id),
            attachments=tuple(stored),
        )
        try:
            outcome = sink.submit_tracked(message, chat)
        except Exception:
            self.turns.abandon(turn)
            raise
        task = asyncio.ensure_future(self._settle(turn, outcome))
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)
        return web.json_response(answer, status=202)

    async def _join(
        self, running: Turn, conversation_id: str, client_message_id: str, caller: Caller,
        sink: TurnJoiner, chat: HttpChatClient, text: str, folder: str = "",
    ) -> web.Response:
        """Put the message to the turn running in its conversation. The journal
        says it joined, then that the model read it; one the turn ends without
        reading runs as the next turn, which `turn.finished` names."""
        message = IncomingMessage(
            ref=ConversationRef(
                channel_id=running.conversation, conversation_id=running.conversation,
                message_id=f"{caller.realm}{_SEP}{client_message_id}", thread_root_id="",
            ),
            text=text, user_id=caller.user_id, username=caller.username or caller.user_id,
            kind=KIND_DM, is_dm=True, mentioned=True, gateway=GATEWAY_HTTP, timestamp=datetime.now(timezone.utc),
            cwd=folder,
            # The caller's own scope rides with the message: a turn of its own,
            # should the running one never read it, runs with their credentials.
            turn=replace(caller.turn, turn_id=running.id, flags=set()) if caller.turn is not None else None,
        )
        joined = await sink.join(message, chat)
        if joined is None:  # the turn ended meanwhile, or the flow cannot take it
            raise Refusal(
                409, "turn_in_progress", "this conversation already has a turn running", turnId=running.id,
            )
        running.joined.append(JoinedMessage(client_message_id, joined, message))
        self.turns.remember(running.conversation, client_message_id, running)
        running.journal.emit(EV_MESSAGE_JOINED, clientMessageId=client_message_id)
        watch = asyncio.ensure_future(self._watch_read(running, client_message_id, joined))
        self._watching.add(watch)
        watch.add_done_callback(self._watching.discard)
        return web.json_response({"turnId": running.id, "conversationId": conversation_id, "joined": True})

    def _folder(self, caller: Caller, agent: str, conversation: str, cwd: object) -> str:
        """The folder the turn's process works in: the one the body names,
        within the caller's roots — or, naming none, the one the
        conversation's last message named, checked again; "" for the agent's
        own. Refused 403 ``cwd_not_allowed`` for a caller with no roots, 422
        ``cwd_refused`` for a folder outside them."""
        if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
            raise Refusal(422, "validation", "`cwd` must be a non-empty string")
        try:
            return self._folders.folder(agent, conversation, cwd, caller.roots)
        except WorkingDirRefused as refused:
            raise Refusal(403 if refused.code == CWD_NOT_ALLOWED else 422, refused.code, str(refused)) from None

    @staticmethod
    async def _watch_read(turn: Turn, client_message_id: str, joined: Joined) -> None:
        try:
            read = await joined.read
        except asyncio.CancelledError:
            return
        if read:
            turn.journal.emit(EV_MESSAGE_READ, clientMessageId=client_message_id)

    async def _settle(self, turn: Turn, outcome) -> TurnOutcome:
        try:
            result = await outcome
        except asyncio.CancelledError:
            self.turns.abandon(turn)  # the engine is stopping: nobody will answer
            raise
        except Exception:
            logger.exception("turn %s: the flow raised", turn.id)
            result = TurnOutcome.ERROR
        unread = [j for j in turn.joined if j.joined.read.done() and j.joined.read.result() is False]
        if not unread or self._draining:
            self.turns.finish(turn, result)
            return result
        # What the turn never read is a turn of its own, named now so the
        # client that posted it goes there for the answer.
        next_id = uuid.uuid4().hex
        self.turns.finish(turn, result, next_turn={"turnId": next_id, "clientMessageIds": [j.client_message_id for j in unread]})
        await self._start_next(turn, next_id, unread)
        return result

    async def _start_next(self, ended: Turn, next_id: str, unread: list[JoinedMessage]) -> None:
        entry = self._agents.get(ended.agent)
        if entry is None:
            return
        sink, chat = entry
        for j in unread:
            self.turns.forget_message(ended.conversation, j.client_message_id)  # known by the ended turn until now
        try:
            following, _created = self.turns.start(
                agent=ended.agent, conversation=ended.conversation, owner=ended.owner,
                client_message_id=unread[0].client_message_id, turn_id=next_id,
            )
        except TurnInProgress:
            logger.warning("turn %s: the messages it never read found another turn running; dropped", ended.id)
            return
        await self.turns.replay_owed(following)
        for j in unread[1:]:
            self.turns.remember(ended.conversation, j.client_message_id, following)
        futures = [
            sink.submit_tracked(
                replace(j.message, turn=replace(j.message.turn, turn_id=following.id, flags=set())
                        if j.message.turn is not None else TurnScope(turn_id=following.id)),
                chat,
            )
            for j in unread
        ]
        task = asyncio.ensure_future(self._settle(following, futures[0]))
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)

    def _sweep(self) -> None:
        self.turns.sweep(asyncio.get_running_loop().time())

    async def _events(self, request: web.Request) -> web.Response:
        caller = await self.caller(request, None)
        self._sweep()
        turn = self._owned_turn(request, caller)
        after = self._after(request)
        found = await turn.journal.wait(after, self._wait(request))
        return web.json_response({
            "turnId": turn.id,
            "status": turn.journal.status,
            "events": [e.to_wire() for e in found],
            "cursor": found[-1].seq if found else after,
        })

    async def _trace(self, request: web.Request) -> web.Response:
        """The calls of a turn that has ended, by the token its `turn.finished`
        carried: what the journal said while it ran, kept past the journal's
        retention. The token came to the caller in their own journal, and the
        record is answered to that caller alone — the turn's owner, their realm
        and user, as the journal is — not to anyone of the realm: the arguments
        of one person's calls are theirs. A record written before the owner
        was kept (an older engine's) names nobody, and nobody is ""."""
        caller = await self.caller(request, None)
        record = await self.turns.trace(request.match_info["token"])
        if record is None or record.owner != caller.owner:
            raise Refusal(404, "not_found", "no such trace")
        return web.json_response({
            "token": record.token,
            "agent": record.agent,
            "conversationId": record.conversation_id.removeprefix(f"{caller.realm}{_SEP}"),
            "createdAt": record.created_at,
            "finishedAt": record.finished_at,
            "calls": [
                {
                    "index": call.index, "callId": call.call_id, "tool": call.tool, "caption": call.caption,
                    "remark": call.remark,
                    "args": call.args, "cut": call.cut, "state": call.state, "durationS": call.duration_s,
                }
                for call in decode_calls(record.calls)
            ],
        })

    async def _list_conversations(self, request: web.Request) -> web.Response:
        """The caller's conversations the engine started a turn in since a
        moment: one request for a badge, instead of polling every conversation
        the program knows. Only the caller's own — their realm, their user."""
        caller = await self.caller(request, None)
        agent, _, _ = self._agent(request, caller)
        if self._engine_turns is None:
            raise Refusal(404, "not_found", "this engine does not list engine-started turns")
        since = request.query.get("startedSince", "")
        try:
            datetime.fromisoformat(since)
        except ValueError as exc:
            raise Refusal(422, "validation", "`startedSince` must be an ISO-8601 time") from exc
        prefix = f"{caller.realm}{_SEP}"
        found = [
            {"conversationId": turn.conversation_id.removeprefix(prefix), "startedAt": turn.at}
            for turn in await self._engine_turns(agent, since)
            if turn.conversation_id.startswith(prefix) and turn.user_id == caller.user_id
        ]
        return web.json_response({"conversations": found})

    async def _get_conversation(self, request: web.Request) -> web.Response:
        caller = await self.caller(request, None)
        self._agent(request, caller)
        self._sweep()
        conversation_id = request.match_info["conversation"]
        key = self.conversation_key(caller, conversation_id)
        turn = self.turns.active(key)
        active = None
        if turn is not None and turn.owner == caller.owner:
            active = {"turnId": turn.id, "status": turn.journal.status, "cursor": turn.journal.cursor}
        # Cards the conversation holds outside any turn of this gateway's:
        # raised by a turn on another gateway, forwarded here. Shown to the
        # caller only when the approvals would take their answer: a card's
        # arguments are the asker's business, as a turn's journal is its owner's.
        pending = []
        for held in await self.turns.held_by(key):
            card = approval_card_from_json(held.card)
            if _expired(card.expires_at):
                # The question is over whatever became of the pod that asked
                # it; a card nobody can close any more is let go here.
                await self.turns.release(held.post_id)
                continue
            actions = actions_from_json(held.actions)
            if await self._caller_may_answer(actions, caller):
                pending.append({
                    "postId": held.post_id, **wire_card(card), "actions": [wire_action(a) for a in actions],
                })
        # Notices said while nothing ran — a task called off after the turn:
        # owed to the caller the last turn ran for, and the next turn's journal
        # opens with them.
        owed = [{"code": n.code, "text": n.text} for n in await self.turns.owed(key, caller.owner)]
        return web.json_response({
            "conversationId": conversation_id, "activeTurn": active, "pendingCards": pending, "pendingNotices": owed,
        })

    async def _caller_may_answer(self, actions: tuple[Action, ...], caller: Caller) -> bool:
        if self._dispatcher is None:
            return False
        tokens = {str(a.context.get(APPROVAL_KEY) or "") for a in actions} - {""}
        for token in tokens:
            if await self._dispatcher.may_answer(token, caller.user_id, gateway=GATEWAY_HTTP):
                return True
        return False

    async def _conversation_action(self, request: web.Request) -> web.Response:
        """An answer to a card the conversation holds outside a turn — a
        confirmation raised on another gateway. The same body as a turn's
        actions; the card's own token says what is answered."""
        body = await self.body(request)
        caller = await self.caller(request, body)
        self._agent(request, caller)
        if self._dispatcher is None:
            raise Refusal(404, "not_found", "interactivity is off on this engine")
        key = self.conversation_key(caller, request.match_info["conversation"])
        post_id = str(body.get("postId") or "")
        held = await self.turns.held(post_id)
        actions = actions_from_json(held.actions) if held is not None and held.conversation == key else ()
        action_id = str(body.get("actionId") or "")
        action = next((a for a in actions if a.id == action_id), None)
        if action is None:
            raise Refusal(404, "not_found", "no such control; the card may have been answered")
        token = str(action.context.get(APPROVAL_KEY) or "")
        if not token:
            raise Refusal(409, "not_available", "this control is not a confirmation's")
        value = action.value if action.kind == ACTION_BUTTON else str(body.get("value") or "")
        try:
            outcome = await self._dispatcher.resolve_approval(
                token, value, caller.user_id, gateway=GATEWAY_HTTP, origin=_click_origin(caller, key, action.id),
                answers=_card_answers(body),
            )
        except ClickNotAdmitted as refused:
            raise _not_admitted_refusal(refused) from None
        if outcome is ApprovalOutcome.INVALID:
            raise Refusal(422, "validation", "`answers` are not answers the card's fields take")
        if outcome is ApprovalOutcome.NOT_MINE:
            await self.turns.release(post_id)
        return web.json_response({"outcome": outcome.name.lower()})

    async def _cancel(self, request: web.Request) -> web.Response:
        caller = await self.caller(request, None)
        _, sink, _ = self._agent(request, caller)
        key = self.conversation_key(caller, request.match_info["conversation"])
        turn = self.turns.active(key)
        if turn is None or turn.owner != caller.owner:
            raise Refusal(404, "not_found", "no turn is running in this conversation")
        if isinstance(sink, StoppableSink):
            # The flow ends the turn as stopped: the reply it had, a `stopped`
            # notice, a note for the next turn — the same as a /stop in chat.
            cancelled = await sink.stop(key) is TurnStop.STOPPED  # a word nobody signs: the caller's own
        elif self._control is not None and turn.runtime_session_id:
            cancelled = await self._control.cancel(turn.runtime_session_id)
        else:
            raise Refusal(409, "not_cancellable", "this turn cannot be interrupted here")
        return web.json_response({"turnId": turn.id, "cancelled": cancelled})

    async def _set_mode(self, request: web.Request) -> web.Response:
        """Put the conversation's runtime session in another of the runtime's
        modes (``{"mode": …}``), for an agent whose profile hands them to a
        client (``runtime.session_control``): the modes as they stand after,
        or a refusal with the reason's code. A turn running in the
        conversation has them in its journal too (``session_modes``); with
        none running, the answer is the only word of it."""
        body = await self.body(request)
        caller = await self.caller(request, body)
        agent, sink, _ = self._agent(request, caller)
        mode = body.get("mode")
        if not isinstance(mode, str) or not mode.strip():
            raise Refusal(422, "validation", "`mode` must be a non-empty string")
        if not isinstance(sink, ModeSetter):
            raise Refusal(409, REFUSED_NOT_AVAILABLE, f"agent {agent!r} takes no mode here")
        key = self.conversation_key(caller, request.match_info["conversation"])
        try:
            modes = await sink.set_mode(key, mode.strip())
        except ModeRefused as refused:
            raise Refusal(_MODE_REFUSED_STATUS.get(refused.code, 409), refused.code, str(refused)) from None
        if (running := self.turns.active(key)) is not None:
            running.journal.emit(EV_SESSION_MODES, **wire_modes(modes))
        return web.json_response(wire_modes(modes))

    async def _action(self, request: web.Request) -> web.Response:
        body = await self.body(request)
        caller = await self.caller(request, body)
        turn = self._owned_turn(request, caller)
        if self._dispatcher is None:
            raise Refusal(404, "not_found", "interactivity is off on this engine")
        post_id = str(body.get("postId") or "")
        action_id = str(body.get("actionId") or "")
        posted = turn.posted.get(post_id)
        action = next((a for a in posted or () if a.id == action_id), None)
        if action is None:
            raise Refusal(404, "not_found", "no such control; it may have been retired")
        try:
            # The value is the control's, not the caller's: a button carries
            # its own, a menu offers a fixed set.
            value = control_value(action, str(body.get("value") or ""))
            answered = await answer_control(
                self._dispatcher, action, value, post_id=post_id, user_id=caller.user_id,
                gateway=GATEWAY_HTTP, origin=_click_origin(caller, turn.conversation, action.id),
                answers=_card_answers(body),
            )
        except ClickNotAdmitted as refused:
            # Nothing was answered: the card stays up in the journal, to be
            # answered once the caller is admitted.
            raise _not_admitted_refusal(refused) from None
        except ControlRefused as refused:
            if refused.retire is not None:
                self._retire(turn, post_id, refused.retire)
            raise Refusal(_REFUSED_STATUS[refused.code], refused.code, str(refused)) from None
        if answered.retire is not None:
            self._retire(turn, post_id, answered.retire)
        note = answered.private_note
        return web.json_response({"outcome": answered.outcome, **({"privateNote": note} if note else {})})

    def _retire(self, turn: Turn, post_id: str, text: str) -> None:
        turn.posted.pop(post_id, None)
        turn.blocking.discard(post_id)
        turn.journal.emit(EV_ACTIONS_RETIRED, postId=post_id, text=text)
        if not turn.blocking:
            turn.journal.set_status(STATUS_RUNNING)
