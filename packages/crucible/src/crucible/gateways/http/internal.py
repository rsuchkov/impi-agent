# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The replicas' own routes on the http hub, and the client that calls them.

What one replica hands another (``ports.replica``): a batch of messages for a
conversation the other owns, answered with the turn's outcome once it ran and
what its tools left on the turn's scope (the flags, what waited on a person),
so the turn's result is the same wherever it ran;
a click on a card the other posted, answered with what it did with it — or,
when its admission did not admit the clicker, with what to tell them; and
the question whether a person may answer a card the other asked, before it is shown;
and the fields of a card the other asked, for a person to change.
All four under one shared secret (``Authorization: Bearer``), on the hub's port —
behind the same balancer as the public routes, which is why the secret is a
must and not a hardening.

A message goes over the wire whole but for two things: an attachment's file
travels as its bytes and is written into the owner's attachment store, since
the path it had is this replica's disk; and a turn's secrets stay behind — the
internal route is plain http between pods, and nothing forwarded through it
needs them (a credential a caller sent rides a request pinned to its replica,
which is never forwarded).
"""

import asyncio
import base64
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import aiohttp
from aiohttp import web

from crucible.attachments import AttachmentStore, IncomingFile
from crucible.constant_time import matches_any
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.http.auth import Refusal
from crucible.ports.admission import (
    NOTICE_NOT_ADMITTED,
    ClickNotAdmitted,
    ClickOrigin,
    NotAdmitted,
)
from crucible.ports.card_inputs import CardForm
from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.flow import MessageSink, TrackedSink, TurnOutcome
from crucible.ports.chat.interactions import (
    approval_card_from_json,
    approval_card_to_json,
    form_from_dict,
    form_to_dict,
)
from crucible.ports.chat.keying import ConversationKey, PlatformKey
from crucible.ports.chat.types import (
    CHANGE_INPUTS_VALUE,
    ApprovalCard,
    Attachment,
    ConversationRef,
    EventReport,
    IncomingMessage,
    QuotedMessage,
)
from crucible.ports.replica import ClickKind, ForwardedClick
from crucible.ports.turn import Awaiting, TurnScope

logger = logging.getLogger(__name__)

TURNS_PATH = "/v1/internal/turns"
CLICKS_PATH = "/v1/internal/clicks"
MAY_ANSWER_PATH = "/v1/internal/may-answer"
CARD_FORM_PATH = "/v1/internal/card-form"
# The outcome a forwarded click comes back with when the replica that holds
# its question did not admit the clicker; the verdict rides beside it.
_NOT_ADMITTED_OUTCOME = "NOT_ADMITTED"
# A forwarded turn is awaited whole: a turn waiting on a confirmation can take
# minutes, and the caller has nothing else to do with the connection.
FORWARD_TIMEOUT_S = 900.0


class ForwardFailed(Exception):
    """The owner did not take what was forwarded: unreachable, or it refused."""


class TurnTarget(Protocol):
    """An agent as it runs here: where its messages go, and its chat client on
    a gateway (``interactions.dispatcher.AgentSink`` has this shape)."""

    @property
    def sink(self) -> MessageSink: ...

    def chat_for(self, gateway: str) -> ChatClient: ...


class TurnTargets(Protocol):
    """The agents running here, by name (``interactions.presence.AgentPresence``
    has this shape)."""

    def sink(self, agent: str) -> TurnTarget | None: ...


# -- the message on the wire -----------------------------------------------------


def message_to_wire(msg: IncomingMessage) -> dict[str, Any]:
    """The message as JSON, attachments as bytes, secrets left out."""
    files = []
    for a in msg.attachments:
        try:
            data = Path(a.path).read_bytes()
        except OSError:
            logger.warning("forwarding %s: attachment %s not readable; left out", msg.ref.message_id, a.name)
            continue
        files.append({"name": a.name, "mime": a.mime, "data": base64.b64encode(data).decode("ascii")})
    turn = (
        {
            "turn_id": msg.turn.turn_id,
            "attributes": dict(msg.turn.attributes),
            "flags": sorted(msg.turn.flags),
            # Whether anybody waits in the turn travels with it: the owner
            # must not raise a card the caller said nobody will answer.
            "nobody_waits": msg.turn.nobody_waits,
            "awaiting": [awaiting_to_wire(entry) for entry in msg.turn.awaiting],
        }
        if msg.turn is not None
        else None
    )
    try:
        raw = json.loads(json.dumps(msg.raw))
    except (TypeError, ValueError):
        raw = {}
    return {
        "ref": {
            "channel_id": msg.ref.channel_id,
            "conversation_id": msg.ref.conversation_id,
            "message_id": msg.ref.message_id,
            "thread_root_id": msg.ref.thread_root_id,
        },
        "text": msg.text,
        "user_id": msg.user_id,
        "username": msg.username,
        "timestamp": msg.timestamp.isoformat() if msg.timestamp is not None else None,
        "kind": msg.kind,
        "is_dm": msg.is_dm,
        "mentioned": msg.mentioned,
        "is_from_bot": msg.is_from_bot,
        "gateway": msg.gateway,
        "hop_depth": msg.hop_depth,
        "attachments": files,
        "synthetic": msg.synthetic,
        "turn": turn,
        "quoted": {"author": msg.quoted.author, "text": msg.quoted.text} if msg.quoted else None,
        "engine_started": msg.engine_started,
        "event": {"source": msg.event.source, "text": msg.event.text} if msg.event else None,
        "raw": raw,
    }


def message_from_wire(data: dict[str, Any], attachments: tuple[Attachment, ...] = ()) -> IncomingMessage:
    """The message back, with the attachments as saved here."""
    ref = data["ref"]
    turn = data.get("turn")
    quoted = data.get("quoted")
    event = data.get("event")
    stamp = data.get("timestamp")
    return IncomingMessage(
        ref=ConversationRef(
            channel_id=str(ref["channel_id"]),
            conversation_id=str(ref["conversation_id"]),
            message_id=str(ref["message_id"]),
            thread_root_id=str(ref.get("thread_root_id", "")),
        ),
        text=str(data.get("text", "")),
        user_id=str(data.get("user_id", "")),
        username=str(data.get("username", "")),
        timestamp=datetime.fromisoformat(stamp) if stamp else None,
        kind=str(data.get("kind", "")),
        is_dm=bool(data.get("is_dm", False)),
        mentioned=bool(data.get("mentioned", False)),
        is_from_bot=bool(data.get("is_from_bot", False)),
        gateway=str(data.get("gateway", "")),
        hop_depth=int(data.get("hop_depth", 0)),
        attachments=attachments,
        synthetic=bool(data.get("synthetic", False)),
        turn=(
            TurnScope(
                turn_id=str(turn["turn_id"]),
                attributes={str(k): str(v) for k, v in dict(turn.get("attributes", {})).items()},
                flags=set(turn.get("flags", [])),
                nobody_waits=bool(turn.get("nobody_waits", False)),
                awaiting=_awaiting_from_wire(turn.get("awaiting")),
            )
            if turn
            else None
        ),
        quoted=QuotedMessage(author=str(quoted["author"]), text=str(quoted["text"])) if quoted else None,
        engine_started=bool(data.get("engine_started", False)),
        event=EventReport(source=str(event["source"]), text=str(event["text"])) if event else None,
        raw=dict(data.get("raw") or {}),
    )


def awaiting_to_wire(entry: Awaiting) -> dict[str, Any]:
    """What waited on a person, as JSON. The card goes as the store keeps one
    (``approval_card_to_json``); a card of another kind than ``ApprovalCard``
    — none the engine makes — is left behind."""
    card = entry.card if isinstance(entry.card, ApprovalCard) else None
    return {
        "kind": entry.kind,
        "tool": entry.tool,
        "args": dict(entry.args),
        "question": entry.question,
        "options": list(entry.options),
        "card": approval_card_to_json(card) if card is not None else None,
    }


def awaiting_from_wire(data: dict[str, Any]) -> Awaiting:
    card = data.get("card")
    return Awaiting(
        kind=str(data.get("kind", "")),
        tool=str(data.get("tool", "")),
        args=dict(data.get("args") or {}),
        question=str(data.get("question", "")),
        options=tuple(str(o) for o in data.get("options") or ()),
        card=approval_card_from_json(card) if isinstance(card, str) and card else None,
    )


def _awaiting_from_wire(data: object) -> list[Awaiting]:
    """The entries a scope on the wire carries; none from a sender that sends none."""
    return [awaiting_from_wire(entry) for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


def turn_left_to_wire(scope: TurnScope | None) -> dict[str, Any] | None:
    """What a turn's tools left on its scope once it ran — the flags, and what
    waited on a person — for the replica the turn was forwarded from."""
    if scope is None:
        return None
    return {"flags": sorted(scope.flags), "awaiting": [awaiting_to_wire(entry) for entry in scope.awaiting]}


def take_back_turn_left(msgs: list[IncomingMessage], said: object) -> None:
    """Put what the owner's turn left on each forwarded message's scope back on
    the message's own scope here, as if the turn had run here: the flags it
    left are added, and what waited on a person is the owner's list — which
    began as this one, sent along. An owner that says nothing leaves them."""
    if not isinstance(said, list):
        return
    for msg, left in zip(msgs, said, strict=False):
        if msg.turn is None or not isinstance(left, dict):
            continue
        msg.turn.flags.update(str(code) for code in left.get("flags") or ())
        msg.turn.awaiting[:] = _awaiting_from_wire(left.get("awaiting"))


def wire_files(data: dict[str, Any]) -> list[IncomingFile]:
    files = []
    for f in data.get("attachments") or []:
        try:
            payload = base64.b64decode(str(f.get("data", "")), validate=True)
        except (ValueError, TypeError):
            continue
        files.append(IncomingFile(name=str(f.get("name", "file")), data=payload, mime=str(f.get("mime", ""))))
    return files


def _origin_from_wire(data: object, *, user_id: str, gateway: str) -> ClickOrigin:
    """Who clicked and where, as the replica the click came through saw it."""
    said = data if isinstance(data, dict) else {}
    return ClickOrigin(
        user_id=user_id, gateway=gateway,
        username=str(said.get("username", "")), channel_id=str(said.get("channel_id", "")),
        thread_root_id=str(said.get("thread_root_id", "")), action_id=str(said.get("action_id", "")),
    )


# -- the server side -------------------------------------------------------------


class InternalRoutes:
    """The two routes, for ``HttpHub(routes=internal.routes)``."""

    def __init__(
        self,
        token: str,
        presence: TurnTargets,
        *,
        dispatcher: GatewayDispatcher | None = None,
        attachments: AttachmentStore | None = None,
        keying: ConversationKey | None = None,
    ) -> None:
        if not token:
            raise ValueError("the internal routes need a shared secret")
        self._token = token
        self._presence = presence
        self._dispatcher = dispatcher
        self._attachments = attachments
        self._keying: ConversationKey = keying or PlatformKey()  # the conversation a forwarded file belongs to

    @property
    def routes(self) -> list[web.RouteDef]:
        return [
            web.post(TURNS_PATH, self._turns),
            web.post(CLICKS_PATH, self._clicks),
            web.post(MAY_ANSWER_PATH, self._may_answer),
            web.post(CARD_FORM_PATH, self._card_form),
        ]

    async def _body(self, request: web.Request) -> dict[str, Any]:
        presented = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not matches_any([self._token], presented):
            raise Refusal(401, "unauthorized", "the request carries no accepted credentials")
        try:
            data = await request.json()
        except ValueError as exc:
            raise Refusal(422, "validation", "the body is not valid JSON") from exc
        if not isinstance(data, dict):
            raise Refusal(422, "validation", "the body must be a JSON object")
        return data

    async def _turns(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        agent = str(body.get("agent", ""))
        sink = self._presence.sink(agent)
        if sink is None or not isinstance(sink.sink, TrackedSink):
            raise Refusal(404, "unknown_agent", f"agent {agent!r} does not run here")
        wire = body.get("messages")
        if not isinstance(wire, list) or not wire:
            raise Refusal(422, "validation", "`messages` must be a non-empty list")
        waits = []
        taken: list[IncomingMessage] = []
        for data in wire:
            if not isinstance(data, dict):
                raise Refusal(422, "validation", "every message must be a JSON object")
            saved: tuple[Attachment, ...] = ()
            files = wire_files(data)
            msg = message_from_wire(data)
            if files and self._attachments is not None:
                saved = await self._attachments.save_many(agent, self._keying.key(agent, msg), files)
                msg = replace(msg, attachments=saved)
            taken.append(msg)
            waits.append(sink.sink.submit_tracked(msg, sink.chat_for(msg.gateway)))
        logger.info("replica: %d forwarded message(s) for %s taken", len(waits), agent)
        outcomes: list[TurnOutcome] = list(await asyncio.gather(*waits))
        # What the turn's tools left on each message's scope goes back with
        # the outcome: the replica the turn came from answers its caller with
        # it, as if the turn had run there.
        return web.json_response({
            "outcome": outcomes[-1].name,
            "turns": [turn_left_to_wire(msg.turn) for msg in taken],
        })

    async def _clicks(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        if self._dispatcher is None:
            raise Refusal(404, "not_found", "interactivity is off on this engine")
        token, value, user_id, gateway = (
            str(body.get(k, "")) for k in ("token", "value", "user_id", "gateway")
        )
        kind = str(body.get("kind", ""))
        origin = _origin_from_wire(body.get("origin"), user_id=user_id, gateway=gateway)
        answers = body.get("answers")
        if answers is not None and not isinstance(answers, dict):
            raise Refusal(422, "validation", "`answers` must be an object of field names to answers")
        try:
            if kind == ClickKind.APPROVAL.name and value == CHANGE_INPUTS_VALUE:
                outcome = await self._dispatcher.set_card_answers(
                    token, answers or {}, user_id, gateway=gateway, origin=origin,
                )
                answer = ForwardedClick[outcome.name]
            elif kind == ClickKind.APPROVAL.name:
                outcome = await self._dispatcher.resolve_approval(
                    token, value, user_id, gateway=gateway, origin=origin, answers=answers,
                )
                answer = ForwardedClick[outcome.name]
            elif kind == ClickKind.PENDING.name:
                resolved = await self._dispatcher.resolve_pending(token, value, origin=origin)
                answer = ForwardedClick.RESOLVED if resolved else ForwardedClick.NOT_MINE
            else:
                raise Refusal(422, "validation", "`kind` must name a click kind")
        except ClickNotAdmitted as refused:
            # Judged here, where the question and its agent are; told by the
            # replica the click came through, which answers its gateway.
            verdict = refused.verdict
            return web.json_response({
                "outcome": _NOT_ADMITTED_OUTCOME,
                "notAdmitted": {"text": verdict.text, "link": verdict.link, "label": verdict.label, "code": verdict.code},
            })
        return web.json_response({"outcome": answer.name})


    async def _may_answer(self, request: web.Request) -> web.Response:
        """Another replica shows a card this one asked: would this person's answer be taken?"""
        body = await self._body(request)
        if self._dispatcher is None:
            raise Refusal(404, "not_found", "interactivity is off on this engine")
        token, user_id, gateway = (str(body.get(k, "")) for k in ("token", "user_id", "gateway"))
        return web.json_response({"allowed": await self._dispatcher.may_answer(token, user_id, gateway=gateway)})

    async def _card_form(self, request: web.Request) -> web.Response:
        """Another replica shows a card this one asked, and the person would change its fields."""
        body = await self._body(request)
        if self._dispatcher is None:
            raise Refusal(404, "not_found", "interactivity is off on this engine")
        token, user_id, gateway = (str(body.get(k, "")) for k in ("token", "user_id", "gateway"))
        opened = await self._dispatcher.card_form(token, user_id, gateway=gateway)
        if opened is None:
            return web.json_response({"form": None})
        return web.json_response({"agent": opened.agent, "form": form_to_dict(opened.form)})


# -- the client side -------------------------------------------------------------


class HubForwarder:
    """Calls another replica's internal routes (``TurnForwarder`` and
    ``ClickForwarder``). One client session, opened on first use."""

    def __init__(self, token: str, *, timeout_s: float = FORWARD_TIMEOUT_S) -> None:
        self._token = token
        self._timeout_s = timeout_s
        self._session: aiohttp.ClientSession | None = None

    async def forward_turn(self, url: str, agent: str, msgs: list[IncomingMessage]) -> TurnOutcome:
        wire = [await asyncio.to_thread(message_to_wire, m) for m in msgs]
        answer = await self._post(url + TURNS_PATH, {"agent": agent, "messages": wire})
        take_back_turn_left(msgs, answer.get("turns"))
        return TurnOutcome[str(answer.get("outcome", ""))]

    async def forward_click(
        self, url: str, kind: ClickKind, token: str, value: str, user_id: str, gateway: str,
        *, origin: ClickOrigin | None = None, answers: Mapping[str, object] | None = None,
    ) -> ForwardedClick | NotAdmitted:
        body: dict[str, Any] = {"kind": kind.name, "token": token, "value": value, "user_id": user_id, "gateway": gateway}
        if answers is not None:
            body["answers"] = dict(answers)
        if origin is not None:
            body["origin"] = {
                "username": origin.username, "channel_id": origin.channel_id,
                "thread_root_id": origin.thread_root_id, "action_id": origin.action_id,
            }
        answer = await self._post(url + CLICKS_PATH, body)
        outcome = str(answer.get("outcome", ""))
        if outcome == _NOT_ADMITTED_OUTCOME:
            said = answer.get("notAdmitted")
            said = said if isinstance(said, dict) else {}
            return NotAdmitted(
                text=str(said.get("text", "")), link=str(said.get("link", "")), label=str(said.get("label", "")),
                code=str(said.get("code") or NOTICE_NOT_ADMITTED),
            )
        return ForwardedClick[outcome]

    async def ask_may_answer(self, url: str, token: str, user_id: str, gateway: str) -> bool:
        answer = await self._post(url + MAY_ANSWER_PATH, {"token": token, "user_id": user_id, "gateway": gateway})
        return bool(answer.get("allowed"))

    async def ask_card_form(self, url: str, token: str, user_id: str, gateway: str) -> CardForm | None:
        answer = await self._post(url + CARD_FORM_PATH, {"token": token, "user_id": user_id, "gateway": gateway})
        form = answer.get("form")
        return CardForm(str(answer.get("agent", "")), form_from_dict(form)) if isinstance(form, dict) else None

    async def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout_s, sock_connect=5.0),
                headers={"Authorization": f"Bearer {self._token}"},
            )
        try:
            async with self._session.post(url, json=body) as response:
                if response.status != 200:
                    raise ForwardFailed(f"{url}: {response.status} {await response.text()}")
                data = await response.json()
        except aiohttp.ClientError as exc:
            raise ForwardFailed(f"{url}: {exc}") from exc
        except TimeoutError as exc:
            raise ForwardFailed(f"{url}: timed out") from exc
        if not isinstance(data, dict):
            raise ForwardFailed(f"{url}: not a JSON object")
        return data

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
