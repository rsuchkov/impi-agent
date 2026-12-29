# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AdapterRequests: what the runtime asks the engine while it works, answered.

May this tool run — from the agent's allowlist, after a person's yes where the
profile wants one, and never for a file of the runtime's own; what does the
person say to a form the model put to them. The answers of one conversation,
with what they rest on: every call the runtime reported in the turn (a request
may name its call by the id alone), the questions up for a person, and the last
refusal — the runtime may end a turn over one, and the person is then told
which it was.
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acp.schema import (
    AcceptElicitationResponse,
    AllowedOutcome,
    DeclineElicitationResponse,
    DeniedOutcome,
    ElicitationFormSessionMode,
    RequestPermissionResponse,
)

from crucible.ports.agent.confirmation import (
    BuiltinCall,
    BuiltinConfirmation,
    ConfirmOutcome,
)
from crucible.ports.agent.ui import UiBridge, UiOutcome
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.acp.events import (
    STOP_CANCELLED,
    STOP_END_TURN,
    UPDATE_TOOL_CALL,
    UPDATE_TOOL_CALL_UPDATE,
    AcpResult,
    PromptTurn,
    call_changes,
    call_kind,
    call_locations,
)
from crucible.runtimes.acp.forms import form_questions
from crucible.runtimes.acp.permissions import (
    ALLOW_ONCE,
    choose_permission,
    is_engine_tool,
    tool_name,
)
from crucible.runtimes.acp.profiles import AcpProfile
from crucible.runtimes.common.cancellation import is_being_cancelled
from crucible.runtimes.common.limits import ActiveClock

logger = logging.getLogger(__name__)

# What the person reads when the runtime gave a turn up because the engine
# refused one of its tool uses: the request in the runtime's own words.
REFUSED_NOTE = 'I stopped here: "{title}" is not something this agent is allowed to do.'
# The same, for a call a person was to be asked about (``AcpProfile.builtins_to_confirm``)
# and that did not get a yes: why, by how asking ended.
UNCONFIRMED_NOTES = {
    ConfirmOutcome.DENIED: 'I stopped here: "{title}" was declined.',
    ConfirmOutcome.UNANSWERED: 'I stopped here: nobody answered whether "{title}" may run.',
    ConfirmOutcome.NO_APPROVER: 'I stopped here: "{title}" needs a person\'s yes, and there was nobody to ask.',
    ConfirmOutcome.NOBODY_WAITS: 'I stopped here: "{title}" needs a person\'s yes, and nobody waits on this turn.',
}
# The same, for a call a person was to be asked about that the runtime
# offered no way to allow just once.
NO_ALLOW_ONCE_NOTE = 'I stopped here: "{title}" needs a person\'s yes, and the runtime offered no way to allow it just once.'
# The protocol's kinds of a tool call that change files: one that names no
# file it touches cannot be checked against the runtime's home.
WRITE_KINDS = ("edit", "delete", "move")


class _ForbiddenFile(Exception):
    """A tool use refused whatever the allowlist says: what of its files, in a phrase."""


@dataclass
class _Refusal:
    """A tool use of the conversation's own the engine refused in the turn."""

    # What the person reads of it: the request in the runtime's own words, in
    # the note that says why.
    note: str
    call_id: str
    # The model went on to another call after it: a turn that then ends without
    # a word did not end over the refusal.
    went_on: bool = False


class AdapterRequests:
    def __init__(
        self,
        *,
        profile: AcpProfile,
        adapter: Adapter,
        session_id: str,
        home: Path | None,
        kit: Path | None,
        cwd: Path,
        clock: ActiveClock,
        ui_bridge: UiBridge | None,
        confirmation: BuiltinConfirmation | None,
    ) -> None:
        self._profile = profile
        self._adapter = adapter
        # The engine's id for the conversation; "" for a memoryless run, which
        # has no conversation to ask a person in.
        self._session_id = session_id
        # Where no tool use may go, whatever the allowlist says: the runtime's
        # own home, and what the engine laid out beside it — what the runtime
        # reads as its own lives in both. A relative path is of ``cwd``.
        self._home = home.resolve() if home is not None else None
        self._kit = kit.resolve() if kit is not None else None
        self._cwd = cwd
        # Stopped while a person is waited for.
        self._clock = clock
        # How a form the model puts to the person reaches them; None = nobody.
        self._ui = ui_bridge
        # The runtime's own names for the built-ins the profile allows: what a
        # permission request is answered from.
        self.allowed = frozenset(adapter.builtin_tools(profile.tools, skills=bool(profile.skills)))
        # The same for the built-ins a person is asked about before each call
        # (``AcpProfile.builtins_to_confirm``) — asked only of a call the
        # allowlist permits — and whom they are asked through; None = nobody,
        # and such a call is refused.
        self._to_confirm = frozenset(adapter.builtin_tools(profile.builtins_to_confirm, skills=False))
        self._confirmation = confirmation
        # The questions up for a call of the turn's, withdrawn when the turn
        # is stopped (their requests are then answered as cancelled).
        self._asking: set[asyncio.Task[ConfirmOutcome]] = set()
        self._closed = False
        # Every tool call the process reported during the turn, by its id, as
        # it started and was updated — of the conversation's session and of
        # any the runtime started under it (its subagents).
        self._calls: dict[str, dict[str, Any]] = {}
        self._refusal: _Refusal | None = None

    # -- the turn ---------------------------------------------------------------

    def begin_turn(self) -> None:
        self._calls.clear()
        self._refusal = None

    def reported(self, update: Mapping[str, Any], *, own: bool) -> None:
        """An update of the turn's: a call is kept as it is known by now, and
        one the conversation's own session begins after a refusal says the
        model went on."""
        call_id, kind = str(update.get("toolCallId") or ""), update.get("sessionUpdate")
        if call_id and kind in (UPDATE_TOOL_CALL, UPDATE_TOOL_CALL_UPDATE):
            self._calls[call_id] = {**self._calls.get(call_id, {}), **update}
        if own and self._refusal is not None and kind == UPDATE_TOOL_CALL and call_id != self._refusal.call_id:
            self._refusal.went_on = True

    def refusal_ended(self, result: AcpResult) -> str | None:
        """What the person is told of a turn that came to nothing over a
        refused tool use, None for any other: the runtime ended it as
        cancelled, or on its own with neither a word nor another call after
        the refusal. Whether the engine had asked it to stop is the caller's
        to know."""
        if self._refusal is None:
            return None
        silent = result.stop_reason == STOP_END_TURN and not result.text and not self._refusal.went_on
        return self._refusal.note if silent or result.stop_reason == STOP_CANCELLED else None

    def withdraw_questions(self) -> None:
        for asking in list(self._asking):
            asking.cancel()

    def close(self) -> None:
        self._closed = True
        self.withdraw_questions()

    # -- the questions ----------------------------------------------------------

    async def permission(self, tool_call: Any, options: Sequence[Any], *, own: bool) -> RequestPermissionResponse:
        """Whether a tool use may run, from the allowlist. A request may name
        its call by id alone: what the call is, is what it said when it
        started. One asked on a session the runtime started under the
        conversation's (a subagent's, not its ``own``) is answered from the
        same allowlist: the process is the conversation's, whoever in it asks.

        A built-in the profile asks about (``AcpProfile.builtins_to_confirm``) and the
        allowlist permits is put to a person first, the turn's clock stopped
        meanwhile: their yes is allowed once (a window they open is the
        engine's to remember), anything else refused — and the turn stopped
        meanwhile answers the request as cancelled, the question withdrawn.
        Never allowed always: a request that offers no "allow once" is refused
        without asking."""
        asked = tool_call.model_dump(exclude_none=True, by_alias=True)
        call = {**self._calls.get(str(asked.get("toolCallId") or ""), {}), **asked}
        offered = [option.model_dump(exclude_none=True, by_alias=True) for option in options]
        name = tool_name(call, self._adapter)
        allowed = self.allowed
        try:
            self._check_files(call)
        except _ForbiddenFile as why:
            logger.warning("agent %s: tool %s %s; refused", self._profile.name, name, why)
            allowed = frozenset()
        chosen = choose_permission(call, offered, allowed=allowed, adapter=self._adapter)
        kind = next((option.get("kind") for option in offered if option.get("optionId") == chosen), "")
        note = REFUSED_NOTE
        asks_a_person = name in self._to_confirm and not is_engine_tool(call, self._adapter) and str(kind).startswith("allow")
        if asks_a_person and kind != ALLOW_ONCE:
            # A person's yes is for this call: "always" would have the
            # adapter remember it past every window the person opened.
            logger.warning("agent %s: tool %s: the runtime offers no way to allow it once; refused unasked", self._profile.name, name)
            note = NO_ALLOW_ONCE_NOTE
            chosen = choose_permission(call, offered, allowed=frozenset(), adapter=self._adapter)
            kind = next((option.get("kind") for option in offered if option.get("optionId") == chosen), "")
        elif asks_a_person:
            try:
                outcome = await self._ask(name, call)
            except asyncio.CancelledError:
                if self._closed or is_being_cancelled():
                    raise
                logger.info("agent %s: tool %s: the turn was stopped while a person was asked; cancelled", self._profile.name, name)
                return RequestPermissionResponse(outcome=DeniedOutcome())
            logger.info("agent %s: tool %s: asked, %s", self._profile.name, name, outcome.name.lower())
            if outcome is not ConfirmOutcome.ALLOWED:
                note = UNCONFIRMED_NOTES[outcome]
                chosen = choose_permission(call, offered, allowed=frozenset(), adapter=self._adapter)
                kind = next((option.get("kind") for option in offered if option.get("optionId") == chosen), "")
        if own and (chosen is None or str(kind).startswith("reject")):
            self._refusal = _Refusal(
                note=note.format(title=str(call.get("title") or name)), call_id=str(call.get("toolCallId") or ""),
            )
        if chosen is None:
            logger.warning("agent %s: tool %s: no option to answer with; denied", self._profile.name, name)
            return RequestPermissionResponse(outcome=DeniedOutcome())
        logger.info("agent %s: tool %s: %s", self._profile.name, name, kind)
        return RequestPermissionResponse(outcome=AllowedOutcome(option_id=chosen))

    async def _ask(self, name: str, call: Mapping[str, Any]) -> ConfirmOutcome:
        """Put a built-in call to a person and wait for how it ended, the
        turn's clock stopped meanwhile; nobody to ask (no way to, or a
        memoryless run with no conversation to ask in) is ``NO_APPROVER``.
        The question is the turn's: stopping the turn withdraws it
        (``CancelledError``)."""
        if self._confirmation is None or not self._session_id:
            return ConfirmOutcome.NO_APPROVER
        asking = asyncio.ensure_future(self._confirmation.confirm(
            self._profile.name, requested_call(name, call, self._adapter), runtime_session_id=self._session_id,
        ))
        self._asking.add(asking)
        try:
            async with self._clock.pause():
                return await asking
        finally:
            self._asking.discard(asking)

    async def form(self, message: str, mode: Any, *, acp_session_id: str, turn: PromptTurn | None) -> AcceptElicitationResponse | DeclineElicitationResponse:
        """A form the adapter asks the person to fill. Put to them only when it
        is the model's, through a tool its allowlist names — a call of the
        turn in flight, of a tool the profile allows; the program's own
        questions (another model to fall back to, a file to fetch) are not
        the person's to answer here, and what the agent may do is the
        profile's to say. Each question is one card, the turn's clock stopped
        meanwhile; a question left unanswered declines the form, which the model
        is told as the person not answering."""
        call_id = mode.tool_call_id if isinstance(mode, ElicitationFormSessionMode) else None
        started = turn.tool_started.get(call_id) if turn is not None and call_id else None
        if not isinstance(mode, ElicitationFormSessionMode) or mode.session_id != acp_session_id:
            logger.info("agent %s: a form not of this session; declined", self._profile.name)
            return DeclineElicitationResponse(action="decline")
        if started is None or started[0] not in self.allowed:
            logger.info("agent %s: a form of no tool the agent may use (%s); declined", self._profile.name, call_id or "none")
            return DeclineElicitationResponse(action="decline")
        questions = form_questions(message, mode.requested_schema)
        if self._ui is None or not self._session_id or not questions:
            logger.info("agent %s: tool %s: a form with no person or no question to put; declined", self._profile.name, started[0])
            return DeclineElicitationResponse(action="decline")
        content: dict[str, Any] = {}
        async with self._clock.pause():
            for question in questions:
                try:
                    outcome = await self._ui.request(self._session_id, question.request(f"{call_id}:{question.key}"))
                except Exception:
                    logger.exception("agent %s: the question could not be put; declined", self._profile.name)
                    outcome = UiOutcome(cancelled=True)
                value = question.answer(outcome)
                if value is None:
                    logger.info("agent %s: tool %s: the person did not answer", self._profile.name, started[0])
                    return DeclineElicitationResponse(action="decline")
                content[question.key] = value
        logger.info("agent %s: tool %s: answered", self._profile.name, started[0])
        return AcceptElicitationResponse(action="accept", content=content)

    def _check_files(self, call: Mapping[str, Any]) -> None:
        """Raise ``_ForbiddenFile`` for a call refused whatever the allowlist
        says: a file it names (its ``locations``) is the runtime's own, to
        read as much as to write — or it changes files (its kind says so) and
        names none, so which cannot be told."""
        if self._home is None:
            return
        paths = call_locations(call)
        targets = [(self._cwd / path).resolve() for path in paths]
        if any(target.is_relative_to(self._home) for target in targets):
            raise _ForbiddenFile("names a file in the runtime's own home")
        if self._kit is not None and any(target.is_relative_to(self._kit) for target in targets):
            raise _ForbiddenFile("names a file in what the engine laid out for the runtime")
        if not paths and call.get("kind") in WRITE_KINDS:
            raise _ForbiddenFile("changes files without naming one")


def requested_call(name: str, call: Mapping[str, Any], adapter: Adapter) -> BuiltinCall:
    """A permission request's call (merged with what the call said when it
    started) as the port tells it: its input, kind, title and files, the
    changes its content shows — the runtime may send them with the call and
    not with the request, and its files may name more than its changes do —
    and the command it runs, for one that runs one. What the input means is
    the adapter's to read."""
    raw = call.get("rawInput")
    args = dict(raw) if isinstance(raw, Mapping) else {}
    return BuiltinCall(
        tool=name, args=args, kind=call_kind(call.get("kind")), title=str(call.get("title") or ""),
        locations=call_locations(call), changes=adapter.changes_made(name, args, call_changes(call.get("content"))),
        command=adapter.command_run(args),
    )
