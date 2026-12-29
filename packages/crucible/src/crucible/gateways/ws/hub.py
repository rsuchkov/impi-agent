# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""WsHub: one WebSocket endpoint for every client service.

A client service dials ``GET /ws`` with its bearer token and keeps the duplex
socket: it pushes ``message`` frames at any allowed agent and receives that
agent's ``reply``/``notice`` frames on the same connection — no inbound port
on the service side. One hub serves all services and all ws agents; per-agent
state (sink + chat client) is registered by the gateway factory, per-service
connections and outbound buffers live here.

Offline services do not lose replies outright: frames land in a bounded
per-service buffer and are flushed on reconnect (in-memory only — a restart
drops them).

That is protocol 1, what a service gets that says nothing first. A service
whose first frame is ``hello {protocol: 2, features}`` may follow its turns
whole instead (feature ``turns``): every conversation becomes a journal of
events in the http vocabulary, numbered across turns (``WsTurns``), sent as
``event`` frames, replayed from a number on ``subscribe`` (with a ``gap`` frame
when the number is older than what is kept) — and the journal replaces the
buffer. Its cards are live: an ``action`` frame answers a control the way an
http caller does. With ``deltas.text`` / ``deltas.thoughts``, granted only as
far as the operator allows the service (``deltas``), the text as the model
writes it and its reasoning arrive as ``delta`` frames — never journaled,
never replayed, dropped while the service is away. With ``tool_output``,
granted only to a service the operator allows it (``deltas`` again), what the
runtime's built-in tools did — the text they returned, the changes they made,
what a command printed — arrives as ``tool_output`` frames, live the same way:
the one result that leaves a turn, so off unless said. A ``message`` frame may
name the folder the agent works in (``cwd``) when the operator gave the
service roots to name it within; the conversation keeps it for the messages
that name none. For an agent whose profile hands a client its runtime's
session modes and commands (``runtime.session_control``), the journal carries
them (``session_modes``, ``runtime_commands`` events), a ``set_mode`` frame chooses the mode
(answered ``mode_set``, or an ``error`` with the reason's code), and a
``message`` that reads as the runtime's own command (``/status``) is run by
the runtime as written.

Each connection has one writer. Protocol 1 writes as it always did; once a
hello grants protocol 2, every frame of the connection — events, deltas,
answers and refusals alike — goes through its outbox, so the service reads
them in the order they were written. The outbox is bounded: a service that
reads too slowly loses deltas and tool output first (they were for the
moment), and when even
an event finds no room the connection is closed, for the service to come back
and catch up with ``subscribe`` — an event is never dropped while the
connection carries on as if it were not.
"""

import asyncio
import base64
import json
import logging
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from aiohttp import WSCloseCode, WSMsgType, web

from crucible.attachments import AttachmentStore
from crucible.constant_time import find_by_secret
from crucible.gateways.controls import (
    REFUSED_NOT_AVAILABLE,
    REFUSED_NOT_FOUND,
    REFUSED_VALIDATION,
    ControlRefused,
    answer_control,
    control_value,
)
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.journal import (
    EV_ACTIONS_RETIRED,
    EV_SESSION_MODES,
    JOURNAL_RETENTION_S,
    wire_modes,
)
from crucible.gateways.working_dir import ConversationFolders, WorkingDirRefused
from crucible.gateways.ws.events import (
    frame_error,
    frame_files,
    frame_to_incoming,
    internal_conversation,
    split_conversation,
)
from crucible.gateways.ws.turns import (
    CONVERSATION_EVENTS_KEPT,
    FRAME_DELTA,
    FRAME_TOOL_OUTPUT,
    WsFollowedTurn,
    WsTurns,
    event_frame,
)
from crucible.ports.admission import ClickNotAdmitted, ClickOrigin
from crucible.ports.agent.runtime import NO_DELTAS, Deltas
from crucible.ports.agent.session_control import ModeRefused, ModeSetter
from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.directory import AgentDirectory
from crucible.ports.chat.flow import MessageSink, StoppableSink, TurnStop
from crucible.ports.chat.gateway import GATEWAY_WS
from crucible.ports.chat.keying import ConversationKey, PlatformKey
from crucible.ports.chat.types import IncomingMessage, OutgoingFile
from crucible.server_port import bound_port

logger = logging.getLogger(__name__)

_BUFFER_LIMIT = 200

# The protocol a service asks for in its first frame, and what it may ask for.
PROTOCOL_TURNS = 2
FEATURE_TURNS = "turns"  # the conversation as a journal of events (``event``, ``subscribe``, ``action``)
FEATURE_TEXT_DELTAS = "deltas.text"  # the text as the model writes it (``delta`` frames, kind ``text``)
FEATURE_THOUGHT_DELTAS = "deltas.thoughts"  # the model's reasoning as it thinks (kind ``thought``)
FEATURE_TOOL_OUTPUT = "tool_output"  # what the runtime's built-in tools did (``tool_output`` frames)
# What an ``error`` frame of the protocol says went wrong, for the service to act on.
ERROR_PROTOCOL = "protocol"  # a frame of protocol 2 without the hello that grants it
# How many frames a protocol-2 connection's outbox holds while the service
# reads them; past it a delta is dropped, and anything else closes the
# connection (``_Outbox``).
OUTBOX_FRAMES = 1000
# The frames of protocol 1 that wait in the service's reconnect buffer when
# they cannot be sent: what the agent said, journaled nowhere else.
_BUFFERED_FRAMES = ("reply", "notice", "file")
# The frames that were for the moment: dropped, not a reason to close the
# connection, when the outbox has no room.
_LIVE_FRAMES = (FRAME_DELTA, FRAME_TOOL_OUTPUT)


@dataclass(frozen=True)
class _Granted:
    """What a service's hello was granted: its turns followed, and which deltas."""

    turns: bool
    deltas: Deltas


class _Outbox:
    """A protocol-2 connection's frames, written by one writer in the order
    they were queued; ``limit`` of them at most."""

    def __init__(self, ws: web.WebSocketResponse, limit: int) -> None:
        self.ws = ws
        self.frames: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=limit)
        self.writer: asyncio.Task[None] | None = None
        # Whether a frame for the moment (``_LIVE_FRAMES``) was dropped for
        # want of room (said once), and whether the connection is being closed
        # for an event that found none.
        self.dropped_live = False
        self.overflowed = False


class WsHub:
    def __init__(
        self,
        host: str,
        port: int,
        services: Mapping[str, tuple[str, tuple[str, ...] | None]],
        *,
        directory: AgentDirectory | None = None,
        attachments: AttachmentStore | None = None,
        keying: ConversationKey | None = None,
        dispatcher: GatewayDispatcher | None = None,
        deltas: Mapping[str, Deltas] | None = None,
        roots: Mapping[str, tuple[str, ...]] | None = None,
        journal_retention_s: float = JOURNAL_RETENTION_S,
        events_kept: int = CONVERSATION_EVENTS_KEPT,
        outbox_frames: int = OUTBOX_FRAMES,
    ) -> None:
        # services: name -> (bearer token, agent allowlist or None = all ws agents)
        self._host = host
        self._port = port
        # Where a card's answer goes (None: interactivity is off, nothing answers).
        self._dispatcher = dispatcher
        # Per service: what it may be granted live — deltas, tool output; none
        # unless the operator says — and the folders a message of its may name
        # (none: no folder).
        self._deltas_allowed = dict(deltas or {})
        self._roots = dict(roots or {})
        # Per service: what its last hello was granted — kept while it is away,
        # so its conversations go on being journaled for it to catch up on.
        self._granted: dict[str, _Granted] = {}
        # Per service: its live connection's outbox, once a hello granted it
        # protocol 2 — the one way a frame reaches that connection from then on.
        self._outboxes: dict[str, _Outbox] = {}
        self._outbox_frames = outbox_frames
        self._closing: set[asyncio.Task[Any]] = set()
        self.turns = WsTurns(self._publish, retention_s=journal_retention_s, events_kept=events_kept)
        self._folders = ConversationFolders()
        self._attachments = attachments
        self._keying: ConversationKey = keying or PlatformKey()  # the conversation a file belongs to
        self._by_token: dict[str, tuple[str, tuple[str, ...] | None]] = {
            token: (name, allow) for name, (token, allow) in services.items() if token
        }
        self._directory = directory
        self._agents: dict[str, tuple[MessageSink, ChatClient]] = {}
        self._conns: dict[str, web.WebSocketResponse] = {}
        self._buffers: dict[str, deque[dict]] = {}
        self._runner: web.AppRunner | None = None

    def register_agent(self, agent: str, sink: MessageSink, chat: ChatClient) -> None:
        """Called by the gateway factory for every agent living on this hub."""
        self._agents[agent] = (sink, chat)

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/ws", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, self._host, self._port).start()
        logger.info(
            "ws hub on ws://%s:%d/ws (%d service(s), %d agent(s))",
            self._host, self.port, len(self._by_token), len(self._agents),
        )

    @property
    def port(self) -> int:
        """The port the hub listens on — the one the system chose, after
        ``start``, when it was built with 0."""
        return bound_port(self._runner, self._port)

    async def stop(self) -> None:
        for ws in list(self._conns.values()):
            await ws.close()
        self._conns.clear()
        for service, outbox in list(self._outboxes.items()):
            self._close_outbox(service, outbox)
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # -- outbound (called by WsChatClient) --------------------------------------

    async def send(
        self, agent: str, internal_conv: str, event: str, text: str, *, code: str = "", link: str = "", label: str = "",
        for_user_id: str = "",
    ) -> None:
        """Deliver an agent's message to the service owning the conversation —
        over its live socket, else into its reconnect buffer. ``code`` names the
        kind of a notice, ``link`` (with its ``label``) a URL the notice carries
        for the person, ``for_user_id`` the one person a notice is for alone;
        each key is present only when there is one."""
        service, client_conv = split_conversation(internal_conv)
        frame = {
            "type": event,
            "agent": agent,
            "conversation_id": client_conv,
            "text": text,
        }
        if code:
            frame["code"] = code
        if link:
            frame["link"] = link
            frame["label"] = label
        if for_user_id:
            frame["for_user_id"] = for_user_id
        await self._deliver(service, frame)

    async def send_file(
        self, agent: str, internal_conv: str, file: OutgoingFile, *, text: str = ""
    ) -> None:
        """Deliver a file the agent sent. Bytes travel base64-encoded inside the
        frame, the same way they arrive — the service may share no filesystem."""
        service, client_conv = split_conversation(internal_conv)
        await self._deliver(
            service,
            {
                "type": "file",
                "agent": agent,
                "conversation_id": client_conv,
                "name": file.name,
                "mime": file.mime,
                "data": base64.b64encode(file.data).decode("ascii"),
                "text": text,
            },
        )

    # -- protocol 2: turns followed whole (called by WsChatClient) ---------------

    def follows(self, internal_conv: str) -> bool:
        """Whether the service owning the conversation follows its turns: its
        last hello was granted ``turns``. Then what the agent says there is a
        journal event, not a protocol-1 frame."""
        service, _ = split_conversation(internal_conv)
        return self._follows_turns(service)

    def _follows_turns(self, service: str) -> bool:
        granted = self._granted.get(service)
        return granted is not None and granted.turns

    def follow(self, agent: str, msg: IncomingMessage, turn_id: str) -> WsFollowedTurn | None:
        """The turn as its service follows it, when it does (``TurnFollower``)."""
        if not self.follows(msg.conversation_id):
            return None
        service, _ = split_conversation(msg.conversation_id)
        return self.turns.follow(agent, msg, turn_id, self._granted[service].deltas, self._publish)

    def emit(self, agent: str, internal_conv: str, event_type: str, /, **payload: Any) -> None:
        """An event of the agent's in a followed conversation: journaled, and
        sent while the service is connected."""
        self.turns.emit(agent, internal_conv, event_type, **payload)

    def _publish(self, internal_conv: str, frame: dict[str, Any]) -> None:
        """Queue a frame of protocol 2 for the service's live connection; with
        none granted protocol 2, it is dropped — an event is in the journal
        to catch up on, a delta was for the moment."""
        service, _ = split_conversation(internal_conv)
        outbox = self._outboxes.get(service)
        if outbox is not None:
            self._queue(service, outbox, frame)

    def _queue(self, service: str, outbox: _Outbox, frame: dict[str, Any]) -> None:
        """Put a frame in the connection's outbox. With no room, a delta is
        dropped; anything else closes the connection (an event is in the
        journal, a frame of protocol 1 goes to the reconnect buffer)."""
        if not outbox.overflowed:
            try:
                outbox.frames.put_nowait(frame)
                return
            except asyncio.QueueFull:
                if frame.get("type") in _LIVE_FRAMES:
                    if not outbox.dropped_live:
                        outbox.dropped_live = True
                        logger.info(
                            "ws service %s reads too slowly: deltas and tool output are dropped while its outbox is full (%d frames)",
                            service, self._outbox_frames,
                        )
                    return
                outbox.overflowed = True
                logger.warning(
                    "ws service %s reads too slowly: its outbox is full (%d frames) — closing the connection, "
                    "for it to come back and catch up with subscribe", service, self._outbox_frames,
                )
                closing = asyncio.ensure_future(outbox.ws.close(code=WSCloseCode.TRY_AGAIN_LATER, message=b"outbox full"))
                self._closing.add(closing)
                closing.add_done_callback(self._closing.discard)
        if frame.get("type") in _BUFFERED_FRAMES:
            self._buffer(service, frame)

    async def _write(self, service: str, outbox: _Outbox) -> None:
        """Send a connection's frames of protocol 2 in the order they were queued."""
        while True:
            frame = await outbox.frames.get()
            try:
                await outbox.ws.send_json(frame)
            except (ConnectionError, RuntimeError):
                logger.debug("ws send to %s failed mid-flight; the journal keeps the events", service)
                if frame.get("type") in _BUFFERED_FRAMES:
                    self._buffer(service, frame)
                return

    def _open_outbox(self, service: str, ws: web.WebSocketResponse) -> None:
        """Give the connection its outbox and writer, once — every frame of
        the connection goes through it from now on."""
        current = self._outboxes.get(service)
        if current is not None and current.ws is ws:
            return
        if current is not None:
            self._close_outbox(service, current)
        outbox = self._outboxes[service] = _Outbox(ws, self._outbox_frames)
        outbox.writer = asyncio.ensure_future(self._write(service, outbox))

    def _close_outbox(self, service: str, outbox: _Outbox) -> None:
        """Stop the connection's writer; what of protocol 1 it had not sent
        waits in the reconnect buffer."""
        if self._outboxes.get(service) is outbox:
            del self._outboxes[service]
        if outbox.writer is not None:
            outbox.writer.cancel()
        while not outbox.frames.empty():
            frame = outbox.frames.get_nowait()
            if frame.get("type") in _BUFFERED_FRAMES:
                self._buffer(service, frame)

    async def _send_back(self, service: str, ws: web.WebSocketResponse, frame: dict[str, Any]) -> None:
        """A frame for the connection a frame came in on: through its outbox
        once it speaks protocol 2, else straight onto the socket."""
        outbox = self._outboxes.get(service)
        if outbox is not None and outbox.ws is ws:
            self._queue(service, outbox, frame)
        else:
            await ws.send_json(frame)

    async def _deliver(self, service: str, frame: dict) -> None:
        outbox = self._outboxes.get(service)
        if outbox is not None:
            self._queue(service, outbox, frame)
            return
        ws = self._conns.get(service)
        if ws is not None and not ws.closed:
            try:
                await ws.send_json(frame)
                return
            except ConnectionError:
                logger.debug("ws send to %s failed mid-flight; buffering", service)
        self._buffer(service, frame)

    def _buffer(self, service: str, frame: dict) -> None:
        buffer = self._buffers.setdefault(service, deque(maxlen=_BUFFER_LIMIT))
        if len(buffer) == _BUFFER_LIMIT:
            logger.warning(
                "ws service %s: outbound buffer full (%d) — dropping the oldest frame",
                service, _BUFFER_LIMIT,
            )
        buffer.append(frame)

    # -- inbound ---------------------------------------------------------------

    def _service_for_token(self, presented: str) -> tuple[str, tuple[str, ...] | None] | None:
        return find_by_secret(self._by_token.items(), presented)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        entry = self._service_for_token(token)
        if entry is None:
            return web.Response(status=401, text="unknown service token")
        service, allow = entry

        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        # One active connection per service: a reconnect supersedes the old one.
        old = self._conns.get(service)
        self._conns[service] = ws
        if old is not None and not old.closed:
            await old.close()
        logger.info("ws service connected: %s", service)
        # The superseded connection's outbox goes with it; this one speaks
        # protocol 1 until its hello says otherwise.
        superseded = self._outboxes.get(service)
        if superseded is not None:
            self._close_outbox(service, superseded)

        buffer = self._buffers.get(service)
        while buffer:
            await ws.send_json(buffer.popleft())

        first = True
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    # Frame handling must never kill the connection.
                    try:
                        await self._on_frame(service, allow, ws, msg.data, first=first)
                    except Exception:
                        logger.exception("ws frame handling failed (service %s)", service)
                    first = False
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            if self._conns.get(service) is ws:
                del self._conns[service]
            outbox = self._outboxes.get(service)
            if outbox is not None and outbox.ws is ws:
                self._close_outbox(service, outbox)
            logger.info("ws service disconnected: %s", service)
        return ws

    async def _on_frame(
        self,
        service: str,
        allow: tuple[str, ...] | None,
        ws: web.WebSocketResponse,
        raw: str,
        *,
        first: bool = False,
    ) -> None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            await self._error(service, ws, "frame is not valid JSON")
            return
        if not isinstance(data, dict):
            await self._error(service, ws, "frame must be a JSON object")
            return
        kind = data.get("type")
        if first and kind != "hello":
            # A connection that does not open with a hello speaks protocol 1,
            # whatever the service's last one was granted.
            self._granted.pop(service, None)
        if kind == "hello":
            await self._hello(service, allow, ws, data)
        elif kind == "subscribe":
            await self._subscribe(service, ws, data)
        elif kind == "action":
            await self._action(service, ws, data)
        elif kind == "agents":
            await self._send_back(service, ws, {"type": "agents", "agents": self._agents_payload(allow)})
        elif kind == "message":
            error = frame_error(data)
            if error is not None:
                await self._error(service, ws, error)
                return
            agent = data["agent"].strip()
            if agent not in self._agents or not self._allowed(agent, allow):
                await self._error(service, ws, f"unknown or not allowed agent {agent!r}")
                return
            sink, chat = self._agents[agent]
            try:
                files = frame_files(data)
            except ValueError as exc:
                await self._error(service, ws, str(exc))
                return
            msg = frame_to_incoming(service, data)
            cwd = data.get("cwd")
            if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
                await self._error(service, ws, "'cwd' must be a non-empty string", code=REFUSED_VALIDATION)
                return
            try:
                folder = self._folders.folder(agent, msg.conversation_id, cwd, self._roots.get(service, ()))
                msg = replace(msg, cwd=folder)
            except WorkingDirRefused as refused:
                await self._error(service, ws, str(refused), code=refused.code)
                return
            if files and self._attachments is not None:
                stored = await self._attachments.save_many(
                    agent, self._keying.key(agent, msg), files
                )
                msg = replace(msg, attachments=stored)
            # Fire-and-forget: a long agent turn must never block the socket.
            sink.submit(msg, chat)
        elif kind == "cancel":
            await self._cancel(service, allow, ws, data)
        elif kind == "set_mode":
            await self._set_mode(service, allow, ws, data)
        else:
            await self._error(service, ws, f"unsupported frame type {kind!r}")

    async def _cancel(
        self, service: str, allow: tuple[str, ...] | None, ws: web.WebSocketResponse, data: dict,
    ) -> None:
        """Stop the turn running in a conversation; the turn itself says so
        there (its reply, then a ``stopped`` notice). The answer here is only
        whether one was running."""
        for field in ("agent", "conversation_id"):
            value = data.get(field)
            if not isinstance(value, str) or not value.strip():
                await self._error(service, ws, f"'{field}' must be a non-empty string")
                return
        agent = data["agent"].strip()
        if agent not in self._agents or not self._allowed(agent, allow):
            await self._error(service, ws, f"unknown or not allowed agent {agent!r}")
            return
        sink, _chat = self._agents[agent]
        if not isinstance(sink, StoppableSink):
            await self._error(service, ws, f"agent {agent!r} cannot be stopped here")
            return
        # The conversation as the flow keys it: the same mapping a message takes.
        key = self._keying.key(agent, frame_to_incoming(service, {**data, "text": ""}))
        stop = await sink.stop(key)  # a word nobody signs: the service's own
        await self._send_back(service, ws, {
            "type": "cancelled", "agent": agent, "conversation_id": data["conversation_id"],
            "cancelled": stop is TurnStop.STOPPED,
        })

    async def _set_mode(
        self, service: str, allow: tuple[str, ...] | None, ws: web.WebSocketResponse, data: dict,
    ) -> None:
        """Put a conversation's runtime session in another of the runtime's
        modes — for an agent whose profile hands them to a client
        (``runtime.session_control``). Answered ``mode_set`` with the mode in
        effect, and journaled as a ``session_modes`` event; refused as an ``error``
        with the reason's code (``session_control_off``, ``unknown_mode``,
        ``no_session``, ``mode_not_set``)."""
        if not self._follows_turns(service):
            await self._error(service, ws, "'set_mode' needs a hello granted 'turns'", code=ERROR_PROTOCOL)
            return
        for name in ("agent", "conversation_id", "mode"):
            value = data.get(name)
            if not isinstance(value, str) or not value.strip():
                await self._error(service, ws, f"'{name}' must be a non-empty string", code=REFUSED_VALIDATION)
                return
        agent, conversation_id, mode = data["agent"].strip(), data["conversation_id"].strip(), data["mode"].strip()
        if agent not in self._agents or not self._allowed(agent, allow):
            await self._error(service, ws, f"unknown or not allowed agent {agent!r}", code=REFUSED_VALIDATION)
            return
        sink, _chat = self._agents[agent]
        if not isinstance(sink, ModeSetter):
            await self._error(service, ws, f"agent {agent!r} takes no mode here", code=REFUSED_NOT_AVAILABLE)
            return
        # The conversation as the flow keys it: the same mapping a message takes.
        incoming = frame_to_incoming(service, {"agent": agent, "conversation_id": conversation_id, "text": ""})
        try:
            modes = await sink.set_mode(self._keying.key(agent, incoming), mode)
        except ModeRefused as refused:
            await self._send_back(service, ws, {
                "type": "error", "code": refused.code, "detail": str(refused), "agent": agent,
                "conversation_id": conversation_id,
            })
            return
        self.emit(agent, incoming.conversation_id, EV_SESSION_MODES, **wire_modes(modes))
        await self._send_back(service, ws, {
            "type": "mode_set", "agent": agent, "conversation_id": conversation_id, "mode": modes.current,
        })

    async def _hello(self, service: str, allow: tuple[str, ...] | None, ws: web.WebSocketResponse, data: dict) -> None:
        """Agree on the protocol: 2 with what the service asks of ``turns``,
        ``deltas.text``, ``deltas.thoughts`` and ``tool_output`` — each of the
        others only beside turns, and only as far as the operator allows the
        service. The answer names what was granted, and the agents the service
        may address."""
        features = data.get("features")
        if data.get("protocol") != PROTOCOL_TURNS:
            await self._error(
                service, ws, f"protocol {data.get('protocol')!r} is not spoken here; {PROTOCOL_TURNS} is",
                code=ERROR_PROTOCOL,
            )
            return
        if not isinstance(features, list) or not all(isinstance(f, str) for f in features):
            await self._error(service, ws, "'features' must be a list of strings", code=ERROR_PROTOCOL)
            return
        turns = FEATURE_TURNS in features
        allowed = self._deltas_allowed.get(service, NO_DELTAS)
        deltas = Deltas(
            text=turns and allowed.text and FEATURE_TEXT_DELTAS in features,
            thoughts=turns and allowed.thoughts and FEATURE_THOUGHT_DELTAS in features,
            tool_output=turns and allowed.tool_output and FEATURE_TOOL_OUTPUT in features,
        )
        self._granted[service] = _Granted(turns, deltas)
        granted = [
            name for name, given in (
                (FEATURE_TURNS, turns), (FEATURE_TEXT_DELTAS, deltas.text), (FEATURE_THOUGHT_DELTAS, deltas.thoughts),
                (FEATURE_TOOL_OUTPUT, deltas.tool_output),
            ) if given
        ]
        logger.info("ws service %s: protocol %d, features %s", service, PROTOCOL_TURNS, ", ".join(granted) or "none")
        self._open_outbox(service, ws)
        await self._send_back(service, ws, {
            "type": "hello", "protocol": PROTOCOL_TURNS, "features": granted, "agents": self._agents_payload(allow),
        })

    async def _subscribe(self, service: str, ws: web.WebSocketResponse, data: dict) -> None:
        """Replay a conversation's events after ``after``: a ``gap`` first when
        some of them are no longer kept — older than the journal holds, or
        from before it began again (the engine restarted, or the
        conversation was quiet past the retention)."""
        if not self._follows_turns(service):
            await self._error(service, ws, "'subscribe' needs a hello granted 'turns'", code=ERROR_PROTOCOL)
            return
        conversation_id, after = data.get("conversation_id"), data.get("after", 0)
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            await self._error(service, ws, "'conversation_id' must be a non-empty string", code=REFUSED_VALIDATION)
            return
        if not isinstance(after, int) or isinstance(after, bool) or after < 0:
            await self._error(service, ws, "'after' must be a non-negative integer", code=REFUSED_VALIDATION)
            return
        conversation = internal_conversation(service, conversation_id.strip())
        self.turns.sweep()
        journal = self.turns.journal(conversation)
        cursor = self.turns.cursor(conversation)
        oldest = journal.oldest if journal is not None else cursor + 1
        if after > cursor or after < oldest - 1:
            await self._send_back(service, ws, {"type": "gap", "conversation_id": conversation_id.strip(), "oldest": oldest})
            after = min(after, oldest - 1)
        # Queued in one go, behind nothing and ahead of anything written next:
        # the service reads the conversation in order.
        for event in journal.since(after) if journal is not None else ():
            await self._send_back(service, ws, event_frame(event))

    async def _action(self, service: str, ws: web.WebSocketResponse, data: dict) -> None:
        """Answer a control of a card in a followed conversation — the same way
        an http caller answers one: the admission asked, the card's own value
        answered, the card retired when its question is over."""
        if not self._follows_turns(service):
            await self._error(service, ws, "'action' needs a hello granted 'turns'", code=ERROR_PROTOCOL)
            return
        for name in ("conversation_id", "post_id", "action_id"):
            value = data.get(name)
            if not isinstance(value, str) or not value.strip():
                await self._error(service, ws, f"'{name}' must be a non-empty string", code=REFUSED_VALIDATION)
                return
        if self._dispatcher is None:
            await self._error(service, ws, "interactivity is off on this engine", code=REFUSED_NOT_AVAILABLE)
            return
        conversation_id, post_id = data["conversation_id"].strip(), data["post_id"].strip()
        conversation = internal_conversation(service, conversation_id)
        posted = self.turns.posted(conversation, post_id)
        action = next((a for a in posted[1] if a.id == data["action_id"]), None) if posted is not None else None
        if posted is None or action is None:
            await self._error(service, ws, "no such control; it may have been answered or retired", code=REFUSED_NOT_FOUND)
            return
        agent = posted[0]
        user_id = str(data.get("user_id") or "")
        origin = ClickOrigin(
            user_id=user_id, gateway=GATEWAY_WS, username=str(data.get("username") or user_id),
            channel_id=conversation, action_id=action.id,
        )
        answers = data.get("answers")
        if answers is not None and not isinstance(answers, dict):
            await self._error(service, ws, "'answers' must be an object of field names to answers", code=REFUSED_VALIDATION)
            return
        try:
            value = control_value(action, str(data.get("value") or ""))
            answered = await answer_control(
                self._dispatcher, action, value, post_id=post_id, user_id=user_id, gateway=GATEWAY_WS, origin=origin,
                answers=answers,
            )
        except ClickNotAdmitted as refused:
            # Nothing was answered: the card stays up, to be answered once the
            # person is admitted.
            verdict = refused.verdict
            frame = {"type": "error", "code": verdict.code, "detail": verdict.text,
                     "conversation_id": conversation_id, "post_id": post_id}
            if verdict.link:
                frame.update(link=verdict.link, label=verdict.label)
            await self._send_back(service, ws, frame)
            return
        except ControlRefused as refused:
            if refused.retire is not None:
                self.retire(agent, conversation, post_id, refused.retire)
            await self._error(service, ws, str(refused), code=refused.code)
            return
        if answered.retire is not None:
            self.retire(agent, conversation, post_id, answered.retire)
        outcome = {"type": "outcome", "conversation_id": conversation_id, "post_id": post_id, "outcome": answered.outcome}
        if answered.private_note:
            outcome["private_note"] = answered.private_note
        await self._send_back(service, ws, outcome)

    def retire(self, agent: str, internal_conv: str, post_id: str, text: str) -> None:
        """A card's controls are gone; ``text`` stands in its place."""
        self.turns.forget_post(post_id)
        self.emit(agent, internal_conv, EV_ACTIONS_RETIRED, postId=post_id, text=text)

    def _agents_payload(self, allow: tuple[str, ...] | None) -> list[dict]:
        infos = {a.name: a for a in self._directory.list_agents()} if self._directory else {}
        payload = []
        for name in sorted(self._agents):
            if not self._allowed(name, allow):
                continue
            info = infos.get(name)
            payload.append({
                "name": name,
                "role": info.role if info else "",
                "description": info.description if info else "",
            })
        return payload

    @staticmethod
    def _allowed(agent: str, allow: tuple[str, ...] | None) -> bool:
        return allow is None or agent in allow

    async def _error(self, service: str, ws: web.WebSocketResponse, detail: str, *, code: str = "") -> None:
        # A code only where protocol 1 had none to say: its frames stay as they were.
        await self._send_back(service, ws, {"type": "error", "detail": detail, **({"code": code} if code else {})})


__all__ = ["WsHub"]
