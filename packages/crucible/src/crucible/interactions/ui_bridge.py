# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""WidgetUiBridge: the concrete UiBridge port.

Turns a mid-turn UI request (the runtime blocking on a confirm/select) into an
interactive widget and BLOCKS until the human answers (or a timeout defaults it).
Unlike the fire-and-forget InteractionService, the click resolves a pending Future the
agent's turn is waiting on — so the turn continues in-place with the answer.

Platform-neutral: it builds neutral ``Action``s and posts through the ChatClient,
so it works over any gateway whose client implements the widget verbs.

In a turn nobody waits in (``TurnScope.nobody_waits``) nothing is posted: the
request is declined at once and left on the turn as a question waiting on a
person (``Awaiting``), for whoever started the turn to put to them.
"""

import asyncio
import logging
import secrets

from crucible.interactions.pending_ui import CONFIRM_NO, CONFIRM_YES, PendingUiRequests
from crucible.interactions.presence import AgentPresence
from crucible.interactions.service import turn_ref
from crucible.ports.agent.ui import UiOutcome, UiRequest
from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.types import (
    ACTION_SELECT,
    Action,
    Choice,
)
from crucible.ports.replica import tag_token
from crucible.ports.turn import AWAITING_QUESTION, Awaiting, TurnPlaces, TurnScopes
from crucible.store.base import SessionStore

logger = logging.getLogger(__name__)

# The dropdown's pre-selection label (engine chrome); the prompt shows above it.
_SELECT_PLACEHOLDER = "Select an option"
# Shown in place of the buttons once a blocking request can no longer be answered,
# so a late click can't hit a stale button (some platforms error on that).
_EXPIRED_MESSAGE = "⌛ This request expired — no answer in time."
_CANCELLED_MESSAGE = "This request was cancelled."


class WidgetUiBridge:
    def __init__(
        self,
        presence: AgentPresence,
        sessions: SessionStore,
        pending: PendingUiRequests,
        *,
        callback_url: str,
        timeout: float = 90.0,
        replica_id: str = "",
        places: TurnPlaces | None = None,
        turns: TurnScopes | None = None,
    ) -> None:
        self._presence = presence
        self._sessions = sessions
        self._pending = pending
        self._callback_url = callback_url
        self._timeout = timeout
        self._replica_id = replica_id  # in front of every token minted here
        # Where the turn answers, so the question goes there (None: the address).
        self._places = places
        # The turn's scope, which says whether anybody waits in it.
        self._turns = turns

    async def request(self, runtime_session_id: str, req: UiRequest) -> UiOutcome:
        scope = self._turns.current(runtime_session_id) if self._turns is not None else None
        if scope is not None and scope.nobody_waits:
            # Nobody to ask in this turn: declined at once, and what would have
            # been asked — the buttons the widget would have drawn — is left
            # for whoever started the turn.
            if self._build_actions(req, "") is not None:
                scope.add_awaiting(Awaiting(
                    kind=AWAITING_QUESTION, tool="", question=self._prompt_text(req),
                    options=(CONFIRM_YES, CONFIRM_NO) if req.method == "confirm" else req.options,
                ))
            logger.info("ui bridge: nobody waits in this turn; %r declined unasked", req.method)
            return UiOutcome(cancelled=True)
        record = await self._sessions.get_by_runtime_session(runtime_session_id)
        poster = self._presence.poster(record.agent, record.last_gateway) if record else None
        if record is None or poster is None:
            logger.warning("ui bridge: no session/poster for %s", runtime_session_id)
            return UiOutcome(cancelled=True)

        token = tag_token(self._replica_id, secrets.token_hex(16))
        actions = self._build_actions(req, token)
        if actions is None:
            # A method we don't render as buttons (free-text input/editor): decline
            # safely rather than hang. ask_user_* tools cover the button cases.
            logger.info("ui bridge: unsupported method %r; declining", req.method)
            return UiOutcome(cancelled=True)

        future = self._pending.register(
            token, method=req.method, agent=record.agent, conversation_id=record.conversation_id
        )
        place = self._places.place(runtime_session_id) if self._places is not None else None
        ref = turn_ref(record, record.last_gateway, place)
        try:
            post_id = await poster.post_actions(
                ref, self._prompt_text(req), actions, callback_url=self._callback_url
            )
        except Exception as exc:
            # The exception summary goes into the message itself: platform error
            # codes (missing_scope, channel_not_found, interactivity off) must be
            # greppable without unfolding the traceback.
            logger.exception("ui bridge: failed to post widget (%s); declining", exc)
            self._pending.discard(token)
            return UiOutcome(cancelled=True)

        try:
            outcome = await asyncio.wait_for(future, timeout=self._timeout)
        except asyncio.TimeoutError:
            self._pending.discard(token)
            logger.info("ui bridge: timed out after %.0fs; defaulting to cancelled", self._timeout)
            await self._retract(poster, post_id, _EXPIRED_MESSAGE)
            return UiOutcome(cancelled=True)
        # A click updates the message itself (the receiver's response). Only a
        # cancel — the timeout above, or the user typing instead of clicking —
        # leaves stale buttons behind, so retract them.
        if outcome.cancelled:
            await self._retract(poster, post_id, _CANCELLED_MESSAGE)
        return outcome

    # -- internals ----------------------------------------------------------

    @staticmethod
    async def _retract(poster: ChatClient, post_id: str, text: str) -> None:
        """Best-effort: drop the widget's buttons. A failure must not break the
        turn (the outcome is already decided)."""
        try:
            await poster.retract(post_id, text)
        except Exception as exc:
            logger.debug("ui bridge: retract failed for post %s (%s)", post_id, exc)

    def _build_actions(self, req: UiRequest, token: str) -> list[Action] | None:
        if req.method == "confirm":
            return [
                Action(id="yes", label=CONFIRM_YES, value=CONFIRM_YES, style="primary",
                       context={"token": token}),
                Action(id="no", label=CONFIRM_NO, value=CONFIRM_NO, style="danger",
                       context={"token": token}),
            ]
        if req.method == "select" and req.options:
            return [
                Action(id="sel", label=_SELECT_PLACEHOLDER, kind=ACTION_SELECT,
                       options=Choice.of(*req.options), context={"token": token})
            ]
        return None

    @staticmethod
    def _prompt_text(req: UiRequest) -> str:
        if req.method == "confirm" and req.message:
            return f"{req.title}\n\n{req.message}".strip() if req.title else req.message
        return req.title or req.message
