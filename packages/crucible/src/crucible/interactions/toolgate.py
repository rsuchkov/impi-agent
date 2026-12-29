# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""ToolGate: the "are you sure?" in front of a tool call.

A tool may declare ``requires_confirmation``; this is the one place that asks.
It sits inside the server that does the work, so it cannot be skipped: the
token the runtime's tool extension authenticates with lives in the agent's own
environment, and a shell in that container could reach the tool server directly
— which is why the extension itself asks nothing. One call, one question.

A human can say "yes, for the next fifteen minutes": the window is the same kind
of window a secret uses — same table, same ladder, same revocation.

Who may answer: the people the deployment names (``approvers``), or — when it
names nobody — the person whose message started the turn. The model reads
text strangers wrote, and in a shared channel the stranger who talked it into
a call must not be the one who approves it; the person who asked the agent is
the one the question is addressed to. Precisely: the person whose message the turn answers (in a burst of messages merged
into one turn, the newest one's author; a scheduled task's turn, the person
who scheduled it); a conversation that names no person at all is answered
by anyone in it. A memoryless run has no conversation to post a card in, so
a gated tool there is refused outright.
`TOOL_APPROVERS` is one set for every agent and gateway — name ids from each
platform the agents run on. A credential, by contrast, is always addressed to
named approvers.
That difference is one argument to the shared registry.

And a window is that conversation's. The people who were asked are the people
it covers: "allow for fifteen minutes" said in one thread does not let the same
tool run unasked in another, where someone else may be talking to the agent
and nobody saw the question. So the window's scope is the tool *in* the
conversation, not the tool alone.

A turn nobody waits in (``TurnScope.nobody_waits`` — a program runs it as a step
and may wait on a person for hours) gets no card: the call does not run, the
model is told there is nobody to ask, and the turn's ``awaiting`` gets the call
as the card would have shown it. The program asks the person its own way; a
yes comes back as ``grant_call`` — that one call, with those arguments, in that
conversation, once — and the next turn's identical call runs without a card.
Nothing is parked here: the model makes the call again, and a call with other
arguments is asked about afresh.
"""

import asyncio
import hashlib
import json
import logging
import secrets as tokens
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from crucible.approvals import (
    Approval,
    PendingApprovals,
    approval_actions,
    humanize,
    verdict_of,
    windows,
)
from crucible.approvals.card_answers import (
    CardAnswerError,
    check_card_form,
    checked_answers,
    initial_answers,
)
from crucible.approvals.ports import AllowedWith, NotAsked
from crucible.interactions.presence import AgentPresence
from crucible.interactions.service import turn_ref
from crucible.ports.agent.confirmation import ConfirmOutcome
from crucible.ports.agent.events import CallAwaiting
from crucible.ports.card_inputs import CardInputs, ToolCall
from crucible.ports.chat.client import ChatClient, ConversationView, WhisperedCards
from crucible.ports.chat.keying import PersonKey, PlatformPerson
from crucible.ports.chat.types import (
    KIND_DM,
    VERDICT_EXPIRED,
    VERDICT_WITHDRAWN,
    Action,
    ApprovalCard,
    CallPreview,
    ConversationRef,
    Form,
)
from crucible.ports.delegation import (
    ON_BEHALF_OF_DIRECT_ATTRIBUTE,
    ON_BEHALF_OF_GATEWAY_ATTRIBUTE,
    parent_turn_of,
)
from crucible.ports.replica import tag_token
from crucible.ports.telemetry import CardAnswered, Telemetry
from crucible.ports.tool_policy import Refuse
from crucible.ports.turn import (
    AWAITING_CONFIRMATION,
    Awaiting,
    TurnFeed,
    TurnPlace,
    TurnPlaces,
    TurnScope,
    TurnScopes,
)
from crucible.store.base import (
    DECISION_ABANDONED,
    DECISION_APPROVED_GRANT,
    DECISION_APPROVED_ONCE,
    DECISION_DENIED,
    DECISION_GRANTED_CALL,
    DECISION_NO_APPROVER,
    DECISION_NOBODY_WAITS,
    DECISION_REUSED_GRANT,
    DECISION_TIMEOUT,
    KIND_TOOL,
    KIND_TOOL_CALL,
    ApprovalAudit,
    ApprovalGrant,
    ApprovalStore,
    SessionRecord,
    SessionStore,
    derive_runtime_session_id,
    gateway_addresses,
)

logger = logging.getLogger(__name__)

# What the card's headline is rewritten to once the question is closed. The
# card keeps its facts — it is the history of what was decided about what.
_ANSWERED = "{words}: {tool}."
_EXPIRED = "⌛ nobody answered in time, so {tool} was refused."
_ABANDONED = "⌛ {tool} was withdrawn before anyone answered."
# The raw arguments on a card without a preview, at most. A platform refuses a
# message past a few thousand characters, and a refused card is a refused call;
# the model's own account of a long argument is not worth that.
ARGUMENTS_LIMIT = 2000


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _set_waiting(views: list[tuple[ConversationView, ConversationRef]], waiting: bool) -> None:
    """Never raises: the view is a courtesy, the question is the thing."""
    for view, ref in views:
        try:
            await view.set_waiting(ref, waiting)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "the conversation's view could not be told the agent %s", "waits" if waiting else "goes on", exc_info=True,
            )


class ToolGate:
    def __init__(
        self,
        presence: AgentPresence,
        sessions: SessionStore,
        ledger: ApprovalStore,
        approvals: PendingApprovals,
        *,
        callback_url: str = "",
        timeout_s: float = 90.0,
        max_grant_s: int = 900,
        max_grant_s_by_gateway: Mapping[str, int] | None = None,
        approvers: frozenset[str] = frozenset(),
        replica_id: str = "",
        people: PersonKey | None = None,
        telemetry: Telemetry | None = None,
        places: TurnPlaces | None = None,
        events: TurnFeed | None = None,
        turns: TurnScopes | None = None,
        call_grant_ttl_s: int = 86400,
        clock: Callable[[], datetime] = _utcnow,
        card_inputs: CardInputs | None = None,
    ) -> None:
        self._presence = presence
        # The application's fields on a card, and what it makes of the
        # answers (``ports.card_inputs``); None: a card asks yes or no.
        self._card_inputs = card_inputs
        # Redraws of a card whose answers changed, held until they finish.
        self._redraws: set[asyncio.Future[None]] = set()
        self._telemetry = telemetry
        self._sessions = sessions
        # Where the turn answers, so the card goes there (None: the address);
        # the turn itself, told that its call now waits on the person; and the
        # turn's scope, which on a task another agent handed on names the
        # gateway the person behind it is known by.
        self._places = places
        self._events = events
        self._turns = turns
        self._ledger = ledger
        self._approvals = approvals
        self._callback_url = callback_url
        self._timeout = timeout_s
        self._replica_id = replica_id  # in front of every token minted here
        # Who a platform id is: the asker on one gateway and the clicker on
        # another are compared as persons, not as ids.
        self._people: PersonKey = people or PlatformPerson()
        # Shorter than a secret's ceiling by default: "let it use bash for a
        # while" is a broader permission than one named credential.
        self._max_grant_s = max_grant_s
        # The ceiling where the turn's gateway has one of its own: a gateway
        # where a cloud model asks gets none (0 — no "allow for a while" on the
        # card, and no window opened elsewhere lets a call from there through),
        # while the panel and the chats keep theirs.
        self._max_grant_s_by_gateway = dict(max_grant_s_by_gateway or {})
        # Who may answer every card, by platform user id. Empty = the person
        # whose message started the turn.
        self._approvers = approvers
        # How long a call granted ahead (``grant_call``) waits to be made.
        self._call_grant_ttl_s = call_grant_ttl_s
        # Every time the gate reads: when a grant opens and lapses, when a
        # card expires, when an answer is recorded.
        self._clock = clock

    def _now_iso(self) -> str:
        return self._clock().isoformat(timespec="seconds")

    async def confirm(
        self,
        agent: str,
        tool: str,
        args: dict[str, Any],
        *,
        runtime_session_id: str,
        preview: CallPreview | None = None,
        display_name: str = "",
        grantable: bool = True,
        asks_inputs: bool = True,
    ) -> ConfirmOutcome | NotAsked | AllowedWith | Refuse:
        """``grantable`` False: the card offers no window and honours none —
        every call of the tool is read by a person. A call granted ahead
        (``grant_call``) runs either way: a person read exactly that call.
        With the application's fields (``card_inputs``), a yes is ``AllowedWith``
        with the arguments it made of the answers, or its ``Refuse``.
        ``asks_inputs`` False: a card about a call nobody can change on the way
        (a runtime's built-in), which asks yes or no alone."""
        started = asyncio.get_running_loop().time()
        request_id = f"rq_{tokens.token_hex(6)}"
        scope = tool_scope(tool, runtime_session_id)
        bound = self._turns.current(runtime_session_id) if self._turns is not None else None
        turn_id = bound.turn_id if bound is not None else ""
        parent_turn_id = parent_turn_of(bound)

        record = await self._sessions.get_by_runtime_session(runtime_session_id)
        place = self._places.place(runtime_session_id) if self._places is not None else None
        # The turn runs on one gateway; its ceiling is that gateway's.
        running_on = _running_on(place, record)
        call = ToolCall(agent, tool, dict(args), runtime_session_id, gateway=running_on, turn=bound, conversation=None)
        try:
            form = await self._form_for(call) if asks_inputs else None
        except ValueError as exc:
            logger.error("tool %s: the card's fields could not be prepared: %s", tool, exc)
            return NotAsked("the confirmation card could not be prepared")

        granted = await self._take_granted_call(agent, tool, args, runtime_session_id)
        if granted is not None:
            # A person read exactly this call; the card's fields, if it has
            # any, were not asked: they hold what the application starts them at.
            outcome = await self._outcome_with_answers(call, form, initial_answers(form) if form is not None else {})
            await self._record(
                agent, scope, _ran_with(args, outcome), DECISION_REUSED_GRANT, started, request_id,
                approver=granted.granted_by, grant_id=granted.id,
            )
            self._tell(agent, tool, "reused_grant", started, turn_id, parent_turn_id)
            return outcome

        ceiling_s = self._ceiling(running_on)
        grantable = grantable and ceiling_s > 0
        grant = await self._ledger.live_grant(KIND_TOOL, agent, scope, now=self._now_iso()) if grantable else None
        kept = _kept_answers(form, grant.answers) if grant is not None and form is not None else {}
        if grant is not None and (form is None or kept is not None):
            # Under the window: with the answers the person gave when they
            # opened it — the model's proposal does not choose for them.
            outcome = await self._outcome_with_answers(call, form, kept or {})
            await self._record(
                agent, scope, _ran_with(args, outcome), DECISION_REUSED_GRANT, started, request_id,
                grant_id=grant.id,
            )
            self._tell(agent, tool, "reused_grant", started, turn_id, parent_turn_id)
            return outcome
        if grant is not None:
            logger.info("tool %s: the window's answers are not among this call's options; asking again", tool)
        if bound is not None and bound.nobody_waits:
            # Nobody waits in this turn: no card, the call does not run, and
            # what would have been asked is the turn's to report.
            await self._record(agent, scope, args, DECISION_NOBODY_WAITS, started, request_id)
            _leave_awaiting(bound, agent, tool, args, preview, display_name)
            self._tell(agent, tool, "nobody_waits", started, turn_id, parent_turn_id)
            return ConfirmOutcome.NOBODY_WAITS

        try:
            answer = await self._ask(
                agent, tool, args, runtime_session_id, preview, display_name, grantable,
                record=record, place=place, ceiling_s=ceiling_s, form=form,
            )
        except asyncio.CancelledError:
            # The caller hung up — the turn was aborted or timed out while the
            # card was up. Nothing may run on this card now, whatever is clicked.
            await self._record(agent, scope, args, DECISION_ABANDONED, started, request_id)
            self._tell(agent, tool, "abandoned", started, turn_id, parent_turn_id)
            raise
        if answer is None:
            # Nowhere to ask. Fail closed, and say so — an engine whose
            # interactivity is off should not be silently running gated tools.
            await self._record(agent, scope, args, DECISION_NO_APPROVER, started, request_id)
            _leave_awaiting(bound, agent, tool, args, preview, display_name)
            self._tell(agent, tool, "no_approver", started, turn_id, parent_turn_id)
            return ConfirmOutcome.NO_APPROVER
        if not answer.allowed:
            decision = DECISION_TIMEOUT if answer.timed_out else DECISION_DENIED
            await self._record(
                agent, scope, args, decision, started, request_id, approver=answer.approver
            )
            if answer.timed_out:
                # Nobody said yes or no: the call still waits on a person, for
                # whoever started the turn to take up. A no is final.
                _leave_awaiting(bound, agent, tool, args, preview, display_name)
            self._tell(agent, tool, "unanswered" if answer.timed_out else "denied", started, turn_id, parent_turn_id)
            return ConfirmOutcome.UNANSWERED if answer.timed_out else ConfirmOutcome.DENIED

        outcome = await self._outcome_with_answers(call, form, dict(answer.answers))
        grant_id = ""
        decision = DECISION_APPROVED_ONCE
        if answer.grant_s > 0 and not isinstance(outcome, Refuse):
            grant_id = await self._open_window(agent, tool, scope, answer, ceiling_s)
            decision = DECISION_APPROVED_GRANT
        await self._record(
            agent, scope, _ran_with(args, outcome), decision, started, request_id,
            approver=answer.approver, grant_id=grant_id,
        )
        self._tell(
            agent, tool, "allowed_for" if answer.grant_s > 0 else "allowed_once", started, turn_id, parent_turn_id,
            answer.grant_s, input_names=tuple(answer.answers),
        )
        return outcome

    async def _form_for(self, call: ToolCall) -> Form | None:
        """The application's fields for this call's card, checked; ValueError
        when it gave fields a card cannot ask with, or could not say."""
        if self._card_inputs is None:
            return None
        try:
            form = await self._card_inputs.inputs(call)
        except Exception as exc:
            raise ValueError(f"the application's card fields raised: {exc!r}") from exc
        if form is None or not form.fields:
            return None
        check_card_form(form)
        return form

    async def _outcome_with_answers(
        self, call: ToolCall, form: Form | None, answers: dict[str, str],
    ) -> ConfirmOutcome | AllowedWith | Refuse:
        """A yes as the call runs with it: the model's arguments on a card
        without fields; on one with them, what the application makes of the
        answers — fail closed when it cannot say."""
        if form is None or self._card_inputs is None:
            return ConfirmOutcome.ALLOWED
        try:
            applied = await self._card_inputs.apply(call, answers)
        except Exception:
            logger.exception("tool %s: the application could not apply the card's answers", call.tool)
            return Refuse("the application could not apply what was chosen on the card")
        if isinstance(applied, Refuse):
            logger.info("tool %s: the application refused the card's answers: %s", call.tool, applied.reason)
            return applied
        return AllowedWith(dict(applied))

    async def running_gateway(self, runtime_session_id: str) -> str:
        """The gateway the conversation's turn runs on — where its card would
        be put up — or "" when nothing says."""
        record = await self._sessions.get_by_runtime_session(runtime_session_id)
        place = self._places.place(runtime_session_id) if self._places is not None else None
        return _running_on(place, record)

    async def grant_call(
        self, agent: str, conversation_id: str, tool: str, args: Mapping[str, Any], *, granted_by: str,
    ) -> ApprovalGrant:
        """Let exactly one call of ``tool`` with exactly ``args`` run without a
        card, made by ``agent`` in the conversation ``conversation_id`` names
        (the engine's key for it, as a ``TurnRequest`` names it). For an
        application whose person said yes in its own place to a call a turn
        reported waiting (``Awaiting``): the next turn's identical call runs,
        once; a call with other arguments is asked about as any other. Lapses
        unused after ``call_grant_ttl_s``. ``granted_by`` is who said yes, for
        the ledger, which gets a row now and another when the call is made.
        Raises ``ValueError`` for arguments that are not JSON."""
        if not granted_by.strip():
            raise ValueError("a call granted ahead needs the person who granted it (granted_by)")
        runtime_session_id = derive_runtime_session_id(agent, conversation_id)
        scope = call_scope(tool, runtime_session_id, args)
        now = self._clock()
        grant = ApprovalGrant(
            id=f"gr_{tokens.token_hex(6)}",
            kind=KIND_TOOL_CALL,
            principal=agent,
            scope=scope,
            granted_by=granted_by,
            granted_at=now.isoformat(timespec="seconds"),
            expires_at=(now + timedelta(seconds=self._call_grant_ttl_s)).isoformat(timespec="seconds"),
        )
        await self._ledger.create_grant(grant)
        await self._ledger.record_decision(
            ApprovalAudit(
                id=f"au_{tokens.token_hex(8)}",
                at=grant.granted_at,
                kind=KIND_TOOL,
                principal=agent,
                scope=tool_scope(tool, runtime_session_id),
                reason="",
                detail=_arguments(dict(args)),
                decision=DECISION_GRANTED_CALL,
                approver=granted_by,
                grant_id=grant.id,
                request_id=f"rq_{tokens.token_hex(6)}",
                duration_ms=0,
            )
        )
        logger.info(
            "tool %s: %s may make one call of it in %s within %s (granted by %s)",
            tool, agent, runtime_session_id, humanize(self._call_grant_ttl_s), granted_by,
        )
        return grant

    async def _take_granted_call(
        self, agent: str, tool: str, args: dict[str, Any], runtime_session_id: str,
    ) -> ApprovalGrant | None:
        """The call granted ahead for exactly this call, used up as it is
        found; None when there is none (or the arguments are not JSON, which
        no grant could have named)."""
        try:
            scope = call_scope(tool, runtime_session_id, args)
        except ValueError:
            return None
        return await self._ledger.take_grant(KIND_TOOL_CALL, agent, scope, now=self._now_iso())

    def _tell(
        self, agent: str, tool: str, outcome: str, started: float, turn_id: str, parent_turn_id: str, grant_s: int = 0,
        *, input_names: tuple[str, ...] = (),
    ) -> None:
        if self._telemetry is None:
            return
        try:
            self._telemetry.record(CardAnswered(
                agent=agent, tool=tool, outcome=outcome,
                wait_s=asyncio.get_running_loop().time() - started, grant_s=grant_s, turn_id=turn_id,
                parent_turn_id=parent_turn_id, input_names=input_names,
            ))
        except Exception:  # noqa: BLE001 - telemetry must never cost the card
            logger.warning("telemetry failed to record a card", exc_info=True)

    async def _ask(
        self,
        agent: str,
        tool: str,
        args: dict[str, Any],
        runtime_session_id: str,
        preview: CallPreview | None,
        display_name: str,
        grantable: bool,
        *,
        record: SessionRecord | None,
        place: TurnPlace | None,
        ceiling_s: int,
        form: Form | None = None,
    ) -> Approval | None:
        # Asked in every gateway the conversation is live in, each at the
        # conversation's address there — in the thread the turn answers in, on
        # the gateway it came through — the person answers wherever they are
        # looking, and the first answer closes every copy. A conversation known
        # in no gateway yet is asked where it last spoke.
        posters: list[tuple[str, ChatClient]] = []
        addresses = gateway_addresses(record) if record is not None else {}
        if record is not None:
            for gateway in sorted(addresses) or [record.last_gateway]:
                poster = self._presence.poster(agent, gateway)
                if poster is not None:
                    posters.append((gateway, poster))
        if record is None or not posters:
            logger.warning("tool gate: nowhere to ask about %s for %s", tool, agent)
            return None

        # Tagged with this replica's id: a click that lands on another replica
        # is handed back here.
        token = tag_token(self._replica_id, tokens.token_hex(16))
        # The record's last user is whoever's message this turn answers (the
        # newest of a merged burst; a scheduled turn's creator). A record that
        # never had a user leaves the set empty: anyone in the conversation.
        # On a turn one agent opened for another, the person is known by the
        # gateway they reached the asker through, not by the engine's door.
        scope = self._turns.current(runtime_session_id) if self._turns is not None else None
        person_gateway = (scope.attributes.get(ON_BEHALF_OF_GATEWAY_ATTRIBUTE, "") if scope is not None else "") or record.last_gateway
        who = self._approvers or (
            frozenset({self._people.key(person_gateway, record.last_user_id)})
            if record.last_user_id
            else frozenset()
        )
        expires_at = (
            self._clock() + timedelta(seconds=self._timeout)
        ).isoformat(timespec="seconds")
        start = initial_answers(form) if form is not None else {}
        card = replace(
            _card(agent, tool, args, preview, display_name=display_name, expires_at=expires_at),
            inputs=form, answers=tuple(start.items()),
        )
        named = _named(tool, display_name)
        actions = approval_actions(token, offers=windows(ceiling_s=ceiling_s) if grantable else ())
        copies: list[tuple[ChatClient, str]] = []  # (poster, post id) of every copy posted

        drawing_now: list[asyncio.Future[None]] = []  # this card's redraws, settled before its last rewrite

        def redraw(answers: Mapping[str, str]) -> None:
            # The person changed what is chosen: every copy shows it, buttons and all.
            nonlocal card
            card = replace(card, answers=tuple(answers.items()))
            drawing = asyncio.ensure_future(self._redraw_all(list(copies), card, actions))
            self._redraws.add(drawing)
            drawing.add_done_callback(self._redraws.discard)
            drawing_now.append(drawing)

        future = self._approvals.register(
            token, kind=KIND_TOOL, principal=agent, scopes=(tool,), approvers=who,
            form=form, answers=start, on_answers=redraw if form is not None else None,
        )
        views: list[tuple[ConversationView, ConversationRef]] = []  # where a platform shows the wait
        # The wait is the turn's, and the turn runs on one gateway: only that
        # gateway's view is told — a copy of the card on another gateway sits
        # in a conversation with no turn there, whose status is nobody's to
        # change (it would be left "working" with nothing working).
        running_on = place.gateway if place is not None else record.last_gateway
        # Where other people read — a channel, a thread in one — the question
        # is put in front of the asker alone, on the gateway the turn came
        # through (where they spoke; on a task's turn the door, which reaches
        # them through the asker's own client) and where the platform can do
        # that (WhisperedCards): the people around could not answer it anyway,
        # and need not watch it. A card addressed to named approvers stays in
        # the open: they are not the asker. On a task's turn the scope says
        # whether the person's conversation is theirs alone — the task's own,
        # the door's, is nobody's to read and would say so of every card.
        whisper_to = record.last_user_id if not self._approvers else ""
        on_behalf_direct = scope.attributes.get(ON_BEHALF_OF_DIRECT_ATTRIBUTE, "") if scope is not None else ""
        for gateway, poster in posters:
            ref = turn_ref(record, gateway, place)
            address = addresses.get(gateway)
            direct = address.direct if address is not None else record.kind == KIND_DM
            if on_behalf_direct:
                direct = on_behalf_direct == "1"
            try:
                post_id = ""
                if whisper_to and not direct and gateway == running_on and isinstance(poster, WhisperedCards):
                    try:
                        post_id = await poster.whisper_confirmation(
                            ref, whisper_to, card, actions, callback_url=self._callback_url
                        )
                    except Exception:
                        # The platform would not (a bot without the permission
                        # to address one person): the question still has to be
                        # asked, so it is asked in the open, as it always was.
                        logger.warning(
                            "tool gate: could not ask %s alone on %s; asking in the open",
                            whisper_to, gateway or "-", exc_info=True,
                        )
                if not post_id:
                    post_id = await poster.post_confirmation(ref, card, actions, callback_url=self._callback_url)
            except Exception:
                logger.warning(
                    "tool gate: could not post the question on %s", gateway or "-", exc_info=True
                )
                continue
            copies.append((poster, post_id))
            if gateway == running_on and isinstance(poster, ConversationView):
                views.append((poster, ref))
        if not copies:
            self._approvals.discard(token)
            return None
        if self._events is not None:
            # Whoever shows the turn — the widget's counter, the journal — says
            # "waiting for you" rather than letting the call look slow.
            self._events.feed(runtime_session_id, CallAwaiting(tool))
        # A platform with a view of the conversation (Slack's agent session)
        # says the agent waits on the person, and that it goes on once they
        # have answered — however the wait ends.
        await _set_waiting(views, True)

        try:
            answer = await asyncio.wait_for(future, timeout=self._timeout)
        except TimeoutError:
            self._approvals.discard(token)
            await _settled(drawing_now)
            await self._rewrite_all(
                copies, _closed(card, _EXPIRED.format(tool=named), VERDICT_EXPIRED)
            )
            await _set_waiting(views, False)
            return Approval(allowed=False, timed_out=True)
        except asyncio.CancelledError:
            # Retire the card first: a click after this must find no question.
            self._approvals.discard(token)
            await _settled(drawing_now)
            await self._rewrite_all(
                copies, _closed(card, _ABANDONED.format(tool=named), VERDICT_WITHDRAWN)
            )
            await _set_waiting(views, False)
            raise
        await _set_waiting(views, False)
        # A redraw still on its way would land after the verdict and bring the
        # buttons back: the verdict is drawn last.
        await _settled(drawing_now)
        if answer.answers:
            card = replace(card, answers=tuple(answer.answers.items()))
        verdict, words = verdict_of(answer)
        headline = _ANSWERED.format(words=words, tool=named)
        # The first answer is the answer: the token went with it (a second click
        # anywhere finds no question), and every copy now says the verdict.
        await self._rewrite_all(copies, _closed(card, headline, verdict, answer.grant_s))
        return answer

    async def _open_window(self, agent: str, tool: str, scope: str, answer: Approval, ceiling_s: int) -> str:
        seconds = min(answer.grant_s, ceiling_s)
        now = self._clock()
        grant = ApprovalGrant(
            id=f"gr_{tokens.token_hex(6)}",
            kind=KIND_TOOL,
            principal=agent,
            scope=scope,
            granted_by=answer.approver,
            granted_at=now.isoformat(timespec="seconds"),
            expires_at=(now + timedelta(seconds=seconds)).isoformat(timespec="seconds"),
            # The person's answers on the card: every call under the window
            # runs with them, not with what the model proposes.
            answers=json.dumps(dict(answer.answers), sort_keys=True) if answer.answers else "",
        )
        await self._ledger.create_grant(grant)
        logger.info(
            "tool %s: %s may run it for %s (granted by %s)",
            tool, agent, humanize(seconds), answer.approver,
        )
        return grant.id

    async def _record(
        self, agent: str, scope: str, args: dict[str, Any], decision: str,
        started: float, request_id: str, *, approver: str = "", grant_id: str = "",
    ) -> None:
        elapsed = asyncio.get_running_loop().time() - started
        await self._ledger.record_decision(
            ApprovalAudit(
                id=f"au_{tokens.token_hex(8)}",
                at=self._now_iso(),
                kind=KIND_TOOL,
                principal=agent,
                scope=scope,
                reason="",
                detail=_arguments(args),
                decision=decision,
                approver=approver,
                grant_id=grant_id,
                request_id=request_id,
                duration_ms=int(elapsed * 1000),
            )
        )
        logger.info("tool %s for %s: %s", scope, agent, decision)

    def _ceiling(self, gateway: str) -> int:
        """How long a window may be for a turn on ``gateway``: the gateway's
        own ceiling when it has one, else the deployment's."""
        return self._max_grant_s_by_gateway.get(gateway, self._max_grant_s)

    async def _redraw_all(self, copies: list[tuple[ChatClient, str]], card: ApprovalCard, actions: list[Action]) -> None:
        """A live card drawn again — what is chosen on it changed — with its
        buttons. Best-effort: the answers are kept whether a copy shows them."""
        for poster, post_id in copies:
            if not post_id:
                continue
            try:
                await poster.update_confirmation(post_id, card, actions, callback_url=self._callback_url)
            except Exception:
                logger.warning("tool gate: could not redraw %s", post_id, exc_info=True)

    async def _rewrite_all(self, copies: list[tuple[ChatClient, str]], card: ApprovalCard) -> None:
        for poster, post_id in copies:
            await self._rewrite(poster, post_id, card)

    @staticmethod
    async def _rewrite(poster, post_id: str, card: ApprovalCard) -> None:
        """Retire the question by rewriting the card with its verdict — still a
        card, drawn the same way, nothing left to click. Best-effort: the
        decision is already made, and a platform hiccup here must not undo it."""
        if not post_id:
            return
        try:
            await poster.update_confirmation(post_id, card)
        except Exception:
            logger.warning("tool gate: could not retire %s", post_id, exc_info=True)


async def _settled(drawings: list[asyncio.Future[None]]) -> None:
    """Every redraw of a card done, however it went."""
    if drawings:
        await asyncio.gather(*drawings, return_exceptions=True)


def _ran_with(args: dict[str, Any], outcome: ConfirmOutcome | AllowedWith | Refuse) -> dict[str, Any]:
    """The arguments the audit records: what the call runs with."""
    return dict(outcome.args) if isinstance(outcome, AllowedWith) else args


def _kept_answers(form: Form, saved: str) -> dict[str, str] | None:
    """A window's answers, when this call's fields still take them all; None
    when they do not (an option this call does not offer, a field it has
    and the window never answered) — the call is asked about afresh."""
    try:
        answers = json.loads(saved) if saved else {}
        if not isinstance(answers, dict):
            return None
        return checked_answers(form, answers, start={}) if set(answers) == {f.name for f in form.fields} else None
    except (ValueError, CardAnswerError):
        return None


def _running_on(place: TurnPlace | None, record: SessionRecord | None) -> str:
    return place.gateway if place is not None else (record.last_gateway if record is not None else "")


def tool_scope(tool: str, runtime_session_id: str) -> str:
    """What a window covers, as the ledger spells it: this tool, in this
    conversation. The conversation is named by its runtime session id — the one
    key the gate is handed — so the same window is found again by the same call."""
    return f"{tool}@{runtime_session_id}"


def arguments_digest(args: Mapping[str, Any]) -> str:
    """The arguments of a call as one fixed-length key: the SHA-256 of their
    canonical JSON (keys sorted, no spaces), so the same arguments give the
    same digest however they were spelled. Raises ``ValueError`` for
    arguments that are not JSON."""
    try:
        canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"the arguments are not JSON: {exc}") from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def call_scope(tool: str, runtime_session_id: str, args: Mapping[str, Any]) -> str:
    """What a call granted ahead covers, as the ledger spells it: this tool,
    in this conversation, with exactly these arguments."""
    return f"{tool_scope(tool, runtime_session_id)}#{arguments_digest(args)}"


def _leave_awaiting(
    bound: TurnScope | None, agent: str, tool: str, args: dict[str, Any],
    preview: CallPreview | None, display_name: str,
) -> None:
    """Leave the call on the turn's scope as waiting on a person, with the
    card the gate would have posted (or did, and nobody answered)."""
    if bound is None:
        return
    bound.add_awaiting(Awaiting(
        kind=AWAITING_CONFIRMATION, tool=tool, args=dict(args),
        card=_card(agent, tool, args, preview, display_name=display_name),
    ))


def _arguments(args: dict[str, Any]) -> str:
    """The call's arguments as one line a human can read.

    Rendered by the card's own hardening, so an argument cannot add structure to
    the question it appears in.
    """
    try:
        rendered = json.dumps(args, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        rendered = str(args)
    if len(rendered) > ARGUMENTS_LIMIT:
        rendered = rendered[: ARGUMENTS_LIMIT - 1] + "…"
    return rendered


def _named(tool: str, display_name: str) -> str:
    """The tool as the card's sentences name it: its display name, quoted, or
    its id."""
    return f"«{display_name}»" if display_name else tool


def _card(
    agent: str,
    tool: str,
    args: dict[str, Any],
    preview: CallPreview | None = None,
    *,
    display_name: str = "",
    expires_at: str = "",
) -> ApprovalCard:
    """The request as data. With a preview: what the tool says the call would
    do — its one-line account as the first row, then row by row, a change as
    ``before → value``. Without one: the arguments, verbatim, as the card's
    block. The headline is the engine's sentence and nothing the model or a
    person wrote goes in it — the tool, by its display name when it declares
    one (the application's own words, like its id), else by its id; the id
    then stays on the card as ``tool``. The preview's title is the card's
    ``title`` — like every value the tool's text, which a renderer hardens as
    a field, where a line break or a mention cannot restyle the card. Each
    channel renders it (``crucible.approvals.card_rows`` says how the title
    and the id become rows)."""
    headline = f"wants to run {_named(tool, display_name)}."
    if preview is None:
        return ApprovalCard(
            agent=agent,
            headline=headline,
            tool=tool,
            display_name=display_name,
            block_label="Arguments" if args else "",
            block=_arguments(args) if args else "",
            block_language="json" if args else "",
            expires_at=expires_at,
        )
    return ApprovalCard(
        agent=agent,
        headline=headline,
        icon="⚠️" if preview.danger else "⚙️",
        title=preview.title,
        tool=tool,
        display_name=display_name,
        fields=tuple(preview.rows),
        # The preview's own verbatim piece, whole: it is what the person is
        # asked to read, and a cut script is a different script.
        block_label=preview.block_label,
        block=preview.block,
        block_language=preview.block_language,
        danger=preview.danger,
        expires_at=expires_at,
    )


def _closed(card: ApprovalCard, headline: str, verdict: str, grant_s: int = 0) -> ApprovalCard:
    """The card once the question is over: same facts, the verdict for a
    headline and as a code, no deadline left to count down to."""
    return replace(card, headline=headline, verdict=verdict, grant_s=grant_s, expires_at="")
