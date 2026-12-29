# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""InteractionService concrete: resolve the conversation, register the pending
interaction/form, then post via the agent's ChatClient.

The composition root wires it with per-agent chat clients, the session /
interaction / form store, and the public callback URL. It implements the
``chat.InteractionService`` port so the tool layer never touches the store or the
posting concretes. This is the OUTBOUND half of the widget/form round-trip; the
INBOUND half (matching the click/submit) is the InteractionDispatcher.
"""

import logging
import secrets
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from crucible.interactions.presence import AgentPresence
from crucible.interactions.screens import ScreenRegistry, post_first_view, refusal
from crucible.ports.chat.interactions import (
    ASK_CHANNELS,
    ASK_SELECT,
    ASK_USERS,
    form_to_json,
)
from crucible.ports.chat.types import (
    ACTION_CHANNEL_SELECT,
    ACTION_SELECT,
    ACTION_USER_SELECT,
    KIND_THREAD,
    PICK_FIELD_BY_KIND,
    Action,
    Choice,
    ConversationRef,
    Form,
)
from crucible.ports.turn import TurnPlace, TurnPlaces
from crucible.store.base import (
    FormRecord,
    FormStore,
    InteractionRecord,
    InteractionStore,
    SessionStore,
    gateway_addresses,
)

logger = logging.getLogger(__name__)

# The dropdown's pre-selection label (engine chrome). The prompt shows above it.
_SELECT_PLACEHOLDER = "Select an option"
_OPEN_LABEL = "📝 Fill in…"  # default wording; a form may bring its own
# ask(style=…) for the workspace pickers -> the Action kind and its placeholder.
# The pick marker itself comes from the ports table, so it can't drift.
_PICKERS = {
    ASK_USERS: (ACTION_USER_SELECT, "Select a person"),
    ASK_CHANNELS: (ACTION_CHANNEL_SELECT, "Select a channel"),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def conversation_ref(record, gateway: str = "") -> ConversationRef:
    """Where to post for a session record: inside its thread when it has one.
    Shared with the file service, which addresses the same conversation. With
    ``gateway``, the conversation's address on that gateway — the platform's
    own ids, which differ from the record's when the conversation is keyed
    across gateways; the record's own fields when none is known for it."""
    address = gateway_addresses(record).get(gateway) if gateway else None
    channel_id = address.channel_id if address else record.channel_id
    conversation_id = address.conversation_id if address else record.conversation_id
    kind = address.kind if address else record.kind
    thread_root = conversation_id if kind == KIND_THREAD else ""
    return ConversationRef(
        channel_id=channel_id,
        conversation_id=conversation_id,
        message_id=conversation_id,
        thread_root_id=thread_root,
    )


def turn_ref(record, gateway: str, place: TurnPlace | None) -> ConversationRef:
    """Where a turn posts on ``gateway``: the conversation's address there, in
    the thread the turn answers in when the address has none of its own — a
    direct message answered under the person's message. On a gateway the turn
    did not come through, and between turns, the address as it stands."""
    ref = conversation_ref(record, gateway)
    if place is None or place.gateway != gateway or ref.thread_root_id or not place.thread_root_id:
        return ref
    return replace(ref, message_id=place.thread_root_id, thread_root_id=place.thread_root_id)


class InteractionService:
    def __init__(
        self,
        presence: AgentPresence,
        sessions: SessionStore,
        interactions: InteractionStore,
        forms: FormStore,
        *,
        callback_url: str,
        screens: ScreenRegistry | None = None,
        places: TurnPlaces | None = None,
    ) -> None:
        self._presence = presence
        self._sessions = sessions
        self._interactions = interactions
        self._forms = forms
        self._callback_url = callback_url
        # The engine's own screens, so a turn can open one (None = none exposed).
        self._screens = screens
        # Where the turn answers, so a widget goes there (None: the address).
        self._places = places

    def _turn_ref(self, record, runtime_session_id: str) -> ConversationRef:
        place = self._places.place(runtime_session_id) if self._places is not None else None
        return turn_ref(record, record.last_gateway, place)

    async def ask(
        self,
        agent: str,
        runtime_session_id: str,
        prompt: str,
        options: list[str],
        *,
        style: str = "buttons",
    ) -> bool:
        record = await self._sessions.get_by_runtime_session(runtime_session_id)
        poster = self._presence.poster(agent, record.last_gateway) if record else None
        if record is None or poster is None:
            logger.warning("widget ask: no session/poster for %s / %s", agent, runtime_session_id)
            return False

        interaction_id = secrets.token_hex(8)
        token = secrets.token_hex(16)
        ref = self._turn_ref(record, runtime_session_id)
        # Register BEFORE posting so an instant click always finds the interaction.
        await self._interactions.create_interaction(
            InteractionRecord(
                interaction_id=interaction_id,
                token=token,
                agent=agent,
                channel_id=record.channel_id,
                conversation_id=record.conversation_id,
                kind=record.kind,
                created_at=_now(),
                gateway=record.last_gateway,
                thread_root_id=ref.thread_root_id,
            )
        )
        ctx: dict[str, str] = {"interaction_id": interaction_id, "token": token}
        if style in _PICKERS:
            # A picker returns a platform id; ``pick`` travels in the context so the
            # click can be resolved to a name (the callback alone wouldn't say).
            kind, placeholder = _PICKERS[style]
            ctx["pick"] = PICK_FIELD_BY_KIND[kind]
            actions = [Action(id="sel", label=placeholder, kind=kind, context=ctx)]
        elif style == ASK_SELECT:
            # One dropdown action; the gateway's codec maps the pick back on click.
            actions = [
                Action(id="sel", label=_SELECT_PLACEHOLDER, kind=ACTION_SELECT,
                       options=Choice.of(*options), context=ctx)
            ]
        else:
            actions = [
                Action(id=f"opt{i}", label=option, value=option, context=ctx)
                for i, option in enumerate(options)
            ]
        await poster.post_actions(ref, prompt, actions, callback_url=self._callback_url)
        return True

    async def open_form(self, agent: str, runtime_session_id: str, form: Form) -> bool:
        record = await self._sessions.get_by_runtime_session(runtime_session_id)
        poster = self._presence.poster(agent, record.last_gateway) if record else None
        if record is None or poster is None:
            logger.warning("form open: no session/poster for %s / %s", agent, runtime_session_id)
            return False

        token = secrets.token_hex(16)
        # context.form marks this as a form-open click (vs a widget choice); the
        # receiver looks the spec up by this token and opens the modal.
        actions = [
            Action(id="openform", label=form.open_label or _OPEN_LABEL, context={"form": token})
        ]
        ref = self._turn_ref(record, runtime_session_id)
        post_id = await poster.post_actions(
            ref, form.intro or form.title, actions, callback_url=self._callback_url
        )
        # Registered AFTER posting, unlike a widget: the record carries the button's
        # own post id so submitting can retire it, and that id exists only now. A
        # click can't outrace this — it travels through the platform first.
        await self._forms.create_form(
            FormRecord(
                token=token,
                agent=agent,
                channel_id=record.channel_id,
                conversation_id=record.conversation_id,
                kind=record.kind,
                spec=form_to_json(form),
                created_at=_now(),
                post_id=post_id,
                gateway=record.last_gateway,
                thread_root_id=ref.thread_root_id,
            )
        )
        return True

    async def open_screen(
        self, agent: str, runtime_session_id: str, name: str, *, user_id: str = "",
        data: dict[str, Any] | None = None,
    ) -> bool:
        """Post an engine screen into the conversation this turn is running in.

        The model chooses to open it and nothing more: the view is rendered by
        the engine, and every click on it afterwards is answered by the engine
        too — no turn, no model, no chance to describe a task that isn't there.
        False when no screen answers to ``name``, the conversation can't be
        resolved, or the screen refuses to appear here — an agent reaching for a
        panel is subject to the same admission as a person typing its command,
        and for the same reason: the panel would be posted into a conversation
        the screen has said it will not appear in. ``data`` is the state the
        screen opens in (a tool posting one provider's Connect, say)."""
        screen = self._screens.get(name) if self._screens else None
        record = await self._sessions.get_by_runtime_session(runtime_session_id)
        poster = self._presence.poster(agent, record.last_gateway) if record else None
        if screen is None or record is None or poster is None:
            return False
        ref = self._ref(record, record.last_gateway)
        denial = await refusal(screen, user_id=user_id, ref=ref, kind=record.kind)
        if denial:
            logger.info("screen %s refused in an agent turn: %s", screen.command, denial)
            return False
        await post_first_view(
            screen, poster, ref,
            agent=agent, user_id=user_id, callback_url=self._callback_url, data=data,
        )
        logger.info("screen %s opened by %s (agent turn)", screen.command, agent)
        return True

    def screen_names(self) -> tuple[str, ...]:
        """What ``open_screen`` will accept here — the words this engine answers."""
        return self._screens.names() if self._screens else ()

    _ref = staticmethod(conversation_ref)
