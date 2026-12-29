# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""InteractionDispatcher: the transport-neutral brain behind interactive callbacks.

A gateway's callback transport (the HTTP receiver for Mattermost, the socket
handler for Slack) normalizes a raw click/submission and calls these methods. The
dispatcher either resolves a blocking mid-turn request (the paused turn continues
in place) or feeds the choice back into the conversation as a new synthetic
message. It knows nothing about HTTP or any platform's payload shape.

Every click is asked of the admission first (``ports.admission``), where the
request it answers says whose agent it is: a click that is not admitted
raises ``ClickNotAdmitted`` before anything is resolved, consumed or drawn,
and the gateway tells the person.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from uuid import uuid4

from crucible.approvals import ApprovalOutcome, PendingApprovals
from crucible.interactions.labels import humanize
from crucible.interactions.pending_ui import PendingUiRequests
from crucible.interactions.ports import FormHandlers
from crucible.interactions.presence import AgentPresence
from crucible.interactions.results import TURN_STOP_ANSWERS, ActionResult
from crucible.interactions.screens import (
    Redrawn,
    ScreenOpened,
    ScreenRegistry,
    ScreenState,
    post_first_view,
    refusal,
)
from crucible.ports.admission import (
    CLICK_APPROVAL,
    CLICK_FORM,
    CLICK_PENDING,
    CLICK_SCREEN,
    CLICK_WIDGET,
    ClickNotAdmitted,
    ClickOrigin,
    NotAdmitted,
    TurnAdmission,
    click_message,
)
from crucible.ports.card_inputs import CardForm
from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.flow import MessageSink, StoppableSink, TurnStop
from crucible.ports.chat.interactions import form_from_json
from crucible.ports.chat.keying import PersonKey, PlatformPerson
from crucible.ports.chat.types import (
    CHANGE_INPUTS_VALUE,
    KIND_THREAD,
    STATIC_FIELD_TYPES,
    Click,
    ConversationRef,
    Form,
    IncomingMessage,
    QuotedMessage,
)
from crucible.ports.replica import (
    ClickForwarder,
    ClickKind,
    ForwardedClick,
    Replica,
    Replicas,
    replica_of,
)
from crucible.store.base import (
    FormRecord,
    FormStore,
    InteractionRecord,
    InteractionStore,
)

logger = logging.getLogger(__name__)

# Replaces the "fill in" message once its form has been answered (engine chrome).
_FORM_SUBMITTED_MESSAGE = "✅ Submitted."


class _ForwardFailed(Exception):
    """The replica a click belongs to is known and did not answer."""


@dataclass(frozen=True)
class AgentSink:
    """Where a resolved click is routed for one agent: its message sink (the
    coalescer) plus the chat client of every gateway it is reached through, by
    gateway name, and which of them is the default — the one an engine-started
    turn goes to, and the one a caller gets when it names no gateway."""

    sink: MessageSink
    gateways: Mapping[str, ChatClient]
    default: str

    @property
    def chat(self) -> ChatClient:
        """The default gateway's chat client."""
        return self.gateways[self.default]

    def chat_for(self, gateway: str) -> ChatClient:
        """The chat client of ``gateway``, or the default's when the agent has
        no such gateway (a message the engine made itself names none)."""
        return self.gateways.get(gateway) or self.chat


@dataclass(frozen=True)
class FormOpen:
    """What a form-open click needs: which agent owns it and the form to render."""

    agent: str
    form: Form


class InteractionDispatcher:
    def __init__(
        self,
        interactions: InteractionStore,
        presence: AgentPresence,
        pending: PendingUiRequests,
        forms: FormStore,
        *,
        screens: ScreenRegistry | None = None,
        approvals: PendingApprovals | None = None,
        handlers: FormHandlers | None = None,
        callback_url: str = "",
        replica: Replica | None = None,
        replicas: Replicas | None = None,
        clicks: ClickForwarder | None = None,
        people: PersonKey | None = None,
        stop_command: str = "",
        admission: TurnAdmission | None = None,
    ) -> None:
        self._interactions = interactions
        self._presence = presence
        self._pending = pending
        self._forms = forms
        # Screens the engine answers itself (empty = every command is an agent's).
        self._screens = screens
        # Requests for authorization waiting on a human (None = nothing here
        # asks for any).
        self._approvals = approvals
        # Handlers for forms the application answers itself, keyed by name
        # (None = nothing does, so every form's values go back into the
        # conversation, which is what a tool wants).
        self._handlers = handlers
        self._callback_url = callback_url
        # This replica, the registry of the others and the way to reach one:
        # a click on a question another replica asked (its id is in the token)
        # is handed to it. All three None = one process, every question here.
        self._replica = replica
        self._replicas = replicas
        self._clicks = clicks
        # Who a platform id is, for the one click whose answer depends on it.
        self._people: PersonKey = people or PlatformPerson()
        # The command word that stops the turn in flight ("stop" for /stop);
        # "" = no such command, a turn is stopped some other way or not at all.
        self._stop_command = stop_command
        # Whether the person who clicked may act now — the same rule the flows
        # ask about a message (None: every click is admitted).
        self._admission = admission

    @property
    def stop_command(self) -> str:
        return self._stop_command

    async def stop_turn(self, agent: str, conversation_id: str, *, gateway: str = "", user_id: str = "") -> TurnStop:
        """Stop ``agent``'s turn in flight in ``conversation_id`` — the
        conversation as ``gateway`` names it; the sink does the keying.
        ``user_id`` is who asks: the turn is its person's to stop."""
        target = self._presence.sink(agent)
        if target is None or not isinstance(target.sink, StoppableSink):
            return TurnStop.UNAVAILABLE
        return await target.sink.stop(conversation_id, gateway=gateway, user_id=user_id)

    async def resolve_approval(
        self, token: str, value: str, user_id: str, *, gateway: str = "", origin: ClickOrigin,
        answers: Mapping[str, object] | None = None,
    ) -> ApprovalOutcome:
        """A click answering a request for authorization — a credential, a
        gated tool call.

        Tried before every other click path, because it is the only one whose
        answer may depend on WHO clicked. Whether it does is per request: a
        credential names its approvers, a tool call the person who asked (or
        TOOL_APPROVERS). A click from somebody outside a named set is reported
        back rather than falling through to a handler that does not check.
        A click from somebody it IS addressed to is then asked of the
        admission, for the agent the request is for, here or on the replica
        that holds it; ``origin`` is the click as the gateway saw it.
        Raises ``ClickNotAdmitted``, the request left waiting. ``answers``:
        answers to the card's fields given with the click (a program's
        one-step answer); ``INVALID`` when the fields do not take them.
        """
        if not token or self._approvals is None:
            return ApprovalOutcome.NOT_MINE
        # The clicker as a person: the request named its approvers the same way.
        person = self._people.key(gateway, user_id)
        principal = self._approvals.principal(token)
        if principal is not None and self._approvals.may_answer(token, person):
            await self._admit_click(principal, CLICK_APPROVAL, origin, text=value)
        outcome = self._approvals.resolve(token, value, person, answers=answers)
        if outcome is ApprovalOutcome.NOT_MINE:
            try:
                forwarded = await self._forward(ClickKind.APPROVAL, token, value, origin, answers=answers)
            except _ForwardFailed:
                return ApprovalOutcome.UNREACHABLE
            if forwarded is not None:
                return ApprovalOutcome[forwarded.name]
        return outcome

    async def card_form(self, token: str, user_id: str, *, gateway: str = "") -> CardForm | None:
        """The fields of a waiting card, holding what is chosen now, for this
        person to change — None when no such card waits (here or on the
        replica that asked it), it has no fields, or they may not answer it."""
        if not token or self._approvals is None:
            return None
        person = self._people.key(gateway, user_id)
        principal = self._approvals.principal(token)
        if principal is not None:
            form = self._approvals.form_of(token) if self._approvals.may_answer(token, person) else None
            return CardForm(principal, form) if form is not None else None
        url = await self._owner_url(token)
        if not url or self._clicks is None:
            return None
        try:
            return await self._clicks.ask_card_form(url, token, user_id, gateway)
        except Exception:
            logger.warning("card form for %s at %s could not be asked", token[:8], url, exc_info=True)
            return None

    async def set_card_answers(
        self, token: str, answers: Mapping[str, object], user_id: str, *, gateway: str = "", origin: ClickOrigin,
    ) -> ApprovalOutcome:
        """Change what is chosen on a waiting card's fields — admitted as a
        click on the card, here or on the replica that asked it; nothing is
        decided. Raises ``ClickNotAdmitted``."""
        if not token or self._approvals is None:
            return ApprovalOutcome.NOT_MINE
        person = self._people.key(gateway, user_id)
        principal = self._approvals.principal(token)
        if principal is not None and self._approvals.may_answer(token, person):
            await self._admit_click(principal, CLICK_APPROVAL, origin, text=CHANGE_INPUTS_VALUE)
        outcome = self._approvals.set_answers(token, answers, person)
        if outcome is ApprovalOutcome.NOT_MINE and principal is None:
            try:
                forwarded = await self._forward(ClickKind.APPROVAL, token, CHANGE_INPUTS_VALUE, origin, answers=answers)
            except _ForwardFailed:
                return ApprovalOutcome.UNREACHABLE
            if forwarded is not None:
                return ApprovalOutcome[forwarded.name]
        return outcome

    async def _owner_url(self, token: str) -> str:
        """The address of the replica that minted ``token``, when it is another's."""
        if self._replica is None or self._replicas is None:
            return ""
        minted_by = replica_of(token)
        if not minted_by or minted_by == self._replica.id:
            return ""
        return await self._replicas.replica_url(minted_by) or ""

    async def may_answer(self, token: str, user_id: str, *, gateway: str = "") -> bool:
        """Whether this person, as the gateway knows them, may answer the
        request — judged as ``resolve_approval`` will judge the click; asked
        of the replica that holds the question when it is another's."""
        if not token or self._approvals is None:
            return False
        if self._approvals.may_answer(token, self._people.key(gateway, user_id)):
            return True
        # Not here (or here and not theirs — a token of our own is never
        # forwarded): the replica whose token it is answers for it.
        url = await self._owner_url(token)
        if not url or self._clicks is None:
            return False
        try:
            return await self._clicks.ask_may_answer(url, token, user_id, gateway)
        except Exception:
            logger.warning("may-answer for replica %s at %s could not be asked", replica_of(token), url, exc_info=True)
            return False

    async def resolve_pending(self, token: str, value: str, *, origin: ClickOrigin) -> bool:
        """A blocking mid-turn confirm/select: resolve the Future the paused turn
        is waiting on so it continues in place. False when ``token`` is not a live
        blocking request (the caller then tries the fire-and-forget path).
        ``origin`` is who clicked, for the admission; raises
        ``ClickNotAdmitted``, the question left waiting."""
        if not token:
            return False
        agent = self._pending.agent_of(token)
        if agent is not None:
            await self._admit_click(agent, CLICK_PENDING, origin, text=value)
        if self._pending.resolve(token, value):
            return True
        try:
            forwarded = await self._forward(ClickKind.PENDING, token, value, origin)
        except _ForwardFailed:
            return False
        return forwarded is ForwardedClick.RESOLVED

    async def _admit_click(
        self, agent: str, kind: str, origin: ClickOrigin, *,
        text: str = "", ref: ConversationRef | None = None, conversation_kind: str = "",
        data: str = "", interaction_id: str = "",
    ) -> None:
        """Ask the admission about a click on ``agent``'s card; raises
        ``ClickNotAdmitted`` when the clicker is not admitted. ``ref`` is the
        conversation when the card's record says it, and is where the person
        is told then."""
        if self._admission is None:
            return
        msg = click_message(
            kind, origin, text=text, ref=ref, conversation_kind=conversation_kind,
            data=data, interaction_id=interaction_id,
        )
        verdict = await self._admission.admit(agent, msg)
        if verdict is None:
            return
        logger.info("%s click for %s by %s not admitted (%s)", kind, agent, origin.user_id or "nobody", verdict.code)
        raise ClickNotAdmitted(verdict, agent=agent, ref=ref)

    async def _forward(
        self, kind: ClickKind, token: str, value: str, origin: ClickOrigin,
        *, answers: Mapping[str, object] | None = None,
    ) -> ForwardedClick | None:
        """What the replica that asked did with the click — None when the token
        is nobody else's (untagged, our own, or its replica is gone). Raises
        ``ClickNotAdmitted`` when that replica's admission did not admit it,
        and ``_ForwardFailed`` when that replica is there and did not answer."""
        url = await self._owner_url(token)
        if not url or self._clicks is None:
            return None
        minted_by = replica_of(token)
        try:
            answer = await self._clicks.forward_click(
                url, kind, token, value, origin.user_id, origin.gateway, origin=origin, answers=answers,
            )
        except Exception:
            logger.warning("click for replica %s at %s could not be forwarded", minted_by, url, exc_info=True)
            raise _ForwardFailed from None
        if isinstance(answer, NotAdmitted):
            raise ClickNotAdmitted(answer)
        return answer

    async def load_form(self, form_token: str, *, origin: ClickOrigin) -> FormOpen | None:
        """Look up a pending form by its token so the transport can open the modal
        (opening is platform-specific). None if unknown / already consumed.
        ``origin`` is who clicked, for the admission; raises
        ``ClickNotAdmitted``, the form left pending."""
        record = await self._forms.get_form(form_token) if form_token else None
        if record is None:
            return None
        await self._admit_click(
            record.agent, CLICK_FORM, origin, ref=_record_ref(record, f"form-{form_token[:12]}"),
            conversation_kind=record.kind,
        )
        return FormOpen(agent=record.agent, form=form_from_json(record.spec))

    async def consume_action(
        self, token: str, value: str, user_id: str, *, pick: str = "", action_id: str = "", data: str = "",
        origin: ClickOrigin,
    ) -> ActionResult:
        """Fire-and-forget widget click: consume the one-shot interaction and feed
        the chosen ``value`` back as a synthetic message → a new turn. ``pick``
        ("user"/"channel") marks a picker, whose value is an id to resolve.
        ``action_id`` and ``data`` are the control's own and the application's
        on it: they ride the message as its ``click``, for the application, and
        the model never sees them. ``origin`` is the click as the gateway saw
        it, for the admission — asked before the interaction is taken, so a
        click that raises ``ClickNotAdmitted`` leaves the widget live."""
        found = await self._interactions.get_interaction(token) if token else None
        if found is None:
            return ActionResult.UNKNOWN
        await self._admit_click(
            found.agent, CLICK_WIDGET, origin,
            text=value, ref=_record_ref(found, f"interact-{found.interaction_id}"),
            conversation_kind=found.kind, data=data, interaction_id=found.interaction_id,
        )
        record = await self._interactions.take_interaction(token)
        if record is None:
            return ActionResult.UNKNOWN
        target = self._presence.sink(record.agent)
        if target is None:
            return ActionResult.UNAVAILABLE
        chat = target.chat_for(record.gateway)  # the click comes back through the widget's gateway
        if pick:
            value = await humanize(value, pick, chat)
        if not value:
            # Surfaces a malformed/unknown callback shape (a codec that failed to
            # find the picked value).
            logger.warning("interaction %s: empty value", record.interaction_id)
        # The click resumes where the widget was: the thread it was posted in
        # when the conversation's address has none (a direct message answered
        # under the person's message), else the conversation itself.
        msg = IncomingMessage(
            ref=_record_ref(record, f"interact-{record.interaction_id}"),
            text=value,
            user_id=user_id,
            kind=record.kind,
            synthetic=True,  # engine-generated from a click, not typed by a human
            gateway=record.gateway,
            click=Click(action_id=action_id, data=data, interaction_id=record.interaction_id),
        )
        target.sink.submit(msg, chat)
        logger.info("interaction %s resolved: %r by %s", record.interaction_id, value, user_id)
        return ActionResult.FED

    def invoke_command(
        self,
        agent: str,
        *,
        channel_id: str,
        conversation_id: str,
        kind: str,
        text: str,
        user_id: str,
        username: str = "",
        quoted: QuotedMessage | None = None,
        gateway: str = "",
        thread_root_id: str = "",
    ) -> ActionResult:
        """A slash command, a message shortcut, a reaction: run it as an
        ordinary turn of the agent, in the conversation it was invoked from —
        the reply is posted there like any other answer. ``quoted`` is the
        message the command points at, carried as somebody else's words;
        ``thread_root_id`` is where the answer goes when that is not the
        conversation itself (a direct message answered in a thread under the
        message a reaction was put on).

        Unlike a click there is no stored record — the transport supplies the
        agent and the conversation it resolved from its own payload.

        Synchronous like the sink it feeds — submitting is fire-and-forget."""
        target = self._presence.sink(agent)
        if target is None:
            return ActionResult.UNAVAILABLE
        thread_root = thread_root_id or (conversation_id if kind == KIND_THREAD else "")
        msg = IncomingMessage(
            ref=ConversationRef(
                channel_id=channel_id,
                conversation_id=conversation_id,
                # Unique per invocation: the flow dedups on this id, so reusing
                # the triggering message's id would swallow repeat invocations.
                message_id=f"cmd-{uuid4().hex[:12]}",
                thread_root_id=thread_root,
            ),
            text=text,
            user_id=user_id,
            username=username,
            kind=kind,
            mentioned=True,  # the command WAS addressed to this agent
            synthetic=True,  # engine-generated from a command, not typed
            quoted=quoted,
            gateway=gateway,
        )
        target.sink.submit(msg, target.chat_for(gateway))
        # What was typed is the person's, and a log is kept: the fact of the
        # command at INFO, its text only when someone asked for everything.
        logger.info(
            "command for %s in %s by %s (%d chars)", agent, conversation_id, user_id, len(text)
        )
        logger.debug("command text for %s: %r", agent, text)
        return ActionResult.FED

    async def open_screen(
        self,
        agent: str,
        command: str,
        *,
        channel_id: str,
        conversation_id: str,
        kind: str,
        user_id: str,
        gateway: str = "",
    ) -> ScreenOpened:
        """A command the ENGINE answers: render its first view and post it as
        ``agent``; ``gateway`` is the one the command came through, which the
        stop word needs to find the conversation.

        Three outcomes, and the caller needs all three: no screen owns the
        command (route it to the agent as usual), a screen owns it and its view
        was posted, or a screen owns it and refused — in which case nothing was
        posted and the reason belongs to whoever asked, privately.
        """
        if self._stop_command and command.lstrip("/") == self._stop_command:
            # Acts, draws nothing: the conversation hears from the turn itself
            # as it ends; the person who asked hears whether there was one.
            stop = await self.stop_turn(agent, conversation_id, gateway=gateway, user_id=user_id)
            logger.info("stop asked for %s in %s by %s: %s", agent, conversation_id, user_id, stop.name.lower())
            return ScreenOpened(owned=True, answer=TURN_STOP_ANSWERS[stop])
        screen = self._screens.get(command) if self._screens else None
        target = self._presence.poster(agent)
        if screen is None or target is None:
            return ScreenOpened(owned=False)
        thread_root = conversation_id if kind == KIND_THREAD else ""
        ref = ConversationRef(
            channel_id=channel_id,
            conversation_id=conversation_id,
            message_id=conversation_id,
            thread_root_id=thread_root,
        )
        # A screen's command is a click on the engine's own panel: asked of
        # the admission like the clicks on it. The stop word above is not —
        # it starts nothing, and a person who may not have a turn may still
        # end one.
        await self._admit_click(
            agent, CLICK_SCREEN, ClickOrigin(user_id=user_id, gateway=gateway, channel_id=channel_id,
                                            thread_root_id=thread_root),
            text=command, ref=ref, conversation_kind=kind,
        )
        # A screen that shows the person's own things declares it, and is
        # refused wherever anybody else could read it.
        denial = await refusal(screen, user_id=user_id, ref=ref, kind=kind)
        if denial:
            # Nothing is posted. Whatever the screen would have drawn, this
            # conversation is not where it may appear.
            logger.info("screen %s refused for %s: %s", screen.command, user_id, denial)
            return ScreenOpened(owned=True, answer=denial)
        await post_first_view(
            screen, target, ref,
            agent=agent, user_id=user_id, callback_url=self._callback_url,
        )
        logger.info("screen %s opened for %s by %s", screen.command, agent, user_id)
        return ScreenOpened(owned=True)

    async def redraw_screen(
        self, state_raw: str, value: str, *, post_id: str, user_id: str, origin: ClickOrigin,
    ) -> Redrawn | None:
        """A click on a screen: render the state it carried and rewrite the same
        message. No turn, no new message — this is a UI, not a conversation.
        None when the click was not a screen's to answer, or was refused; what
        the clicker alone is told travels back in ``Redrawn``. ``origin`` is
        the click as the gateway saw it, for the admission; raises
        ``ClickNotAdmitted``, the message left as it is."""
        state = ScreenState.decode(state_raw)
        screen = self._screens.get(state.screen) if (self._screens and state) else None
        if state is None or screen is None:
            return None
        poster = self._presence.poster(state.agent)
        if poster is None or not post_id:
            return None
        await self._admit_click(state.agent, CLICK_SCREEN, origin, text=value)
        # Asked again, and with no ref: the message exists, so what is left to
        # decide is whether THIS person may drive it. A click carries whoever
        # pressed it, not whoever opened the card.
        if await refusal(screen, user_id=user_id, ref=None):
            logger.info("screen %s: click refused for %s", screen.command, user_id)
            return None
        state = replace(state, post_id=post_id)
        if value:
            # What the control returned (a picked option, a button's value) is the
            # screen's input for this render.
            state = state.with_data(value=value)
        view = await screen.render(state, user_id=user_id)
        await poster.update_cards(post_id, list(view.cards), callback_url=self._callback_url)
        return Redrawn(view.private_note)

    async def submit_form(
        self, state: str, submission: dict, cancelled: bool, user_id: str, *, origin: ClickOrigin,
    ) -> bool:
        """Modal-form submission: consume the pending form and hand the values
        on — to the application when it claims them, otherwise back into the
        conversation as a synthetic message. Returns whether anything took them.

        A CANCELLED modal leaves the form pending on purpose — the "fill in"
        button stays live, so closing the dialog by accident costs nothing. Only
        an actual submission consumes the form and retires the button — once
        the submitter is admitted (``origin``, as the gateway saw them): a
        submission that raises ``ClickNotAdmitted`` leaves the form pending
        too, and its ``ref`` is where the person is told."""
        record = await self._forms.get_form(state) if state else None
        if record is None:
            return False
        if cancelled:
            logger.info("form %s cancelled — its button stays live", state[:8])
            return False
        await self._admit_click(
            record.agent, CLICK_FORM, origin,
            ref=_record_ref(record, f"form-{state[:12]}"), conversation_kind=record.kind,
        )
        await self._forms.delete_form(state)  # one-shot: answered
        if record.handler:
            # Routed by what the form was written with, not by asking handlers
            # whether the token is theirs. That is the difference between a
            # handler failing and the values quietly continuing into somebody's
            # conversation — which for some forms is the one unacceptable
            # outcome.
            return await self._handle_form(record, submission, user_id)
        target = self._presence.sink(record.agent)
        if target is None:
            return False
        chat = target.chat_for(record.gateway)  # the form came back through the gateway it was posted on
        msg = IncomingMessage(
            ref=_record_ref(record, f"form-{state[:12]}"),
            text=await _render_submission(record, submission, chat),
            user_id=user_id,
            kind=record.kind,
            gateway=record.gateway,
            synthetic=True,
        )
        target.sink.submit(msg, chat)
        logger.info("form %s submitted: %d field(s)", state[:8], len(submission))
        await self._retire_button(record, chat)
        return True

    async def _handle_form(
        self, record: FormRecord, submission: dict, user_id: str
    ) -> bool:
        """Give a form's values to the handler it named."""
        handler = self._handlers.get(record.handler) if self._handlers else None
        if handler is None:
            # Named a handler nobody registered: a composition error. The values
            # are dropped rather than sent on — the alternative is guessing, and
            # this is exactly the form whose values must not be guessed about.
            logger.error(
                "form %s names the handler %r, which is not registered — dropped",
                record.token[:8], record.handler,
            )
            return False
        try:
            await handler.handle(record, dict(submission), user_id)
        except Exception:
            logger.exception("form %s: handler %r failed", record.token[:8], record.handler)
            return False
        logger.info("form %s handled by %r", record.token[:8], record.handler)
        return True

    @staticmethod
    async def _retire_button(record: FormRecord, chat: ChatClient) -> None:
        """Strike the "fill in" button off its message once the form is answered —
        the platforms don't do it themselves, and a second click would find
        nothing. Best-effort: a failure must not undo the submission."""
        if not record.post_id:  # written before the engine recorded the post id
            return
        try:
            await chat.retract(record.post_id, _FORM_SUBMITTED_MESSAGE)
        except Exception:
            logger.warning("could not retire the form button %s", record.post_id, exc_info=True)


def _record_ref(record: InteractionRecord | FormRecord, message_id: str) -> ConversationRef:
    """Where a widget's or a form's click resumes: the thread it was posted
    in when the conversation's address has none, else the conversation."""
    thread_root = record.thread_root_id or (record.conversation_id if record.kind == KIND_THREAD else "")
    return ConversationRef(
        channel_id=record.channel_id,
        conversation_id=record.conversation_id,
        message_id=message_id,
        thread_root_id=thread_root,
    )


async def _render_submission(record: FormRecord, submission: dict, chat: ChatClient) -> str:
    """A readable block of the submitted values, keyed by the form's field labels,
    for the agent to parse on its next turn. Picked people/channels are resolved
    to names; a static label field carries no value and is skipped."""
    form = form_from_json(record.spec)
    lines = [f"[form: {form.title}]"]
    for field_ in form.fields:
        if field_.type in STATIC_FIELD_TYPES:
            continue
        value = submission.get(field_.name)
        if isinstance(value, bool):
            value = "yes" if value else "no"
        if value not in (None, ""):
            value = await humanize(str(value), field_.type, chat)
        lines.append(f"- {field_.label}: {value if value not in (None, '') else '—'}")
    return "\n".join(lines)
