# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Requests waiting on a human, and the answers they come back with.

One registry for everything a human authorizes. Two consumers today — a
credential an agent asked for, and a tool call it wants to make — and they
differ in two parameters, not in kind:

* **who may answer.** A named approver for a credential; anyone in the
  conversation for a tool call, which is the behaviour the blocking confirm has
  always had. An empty approver set means the latter.
* **what a yes leaves behind.** "Once" and "for fifteen minutes" differ in
  whether a window is opened, so the answer carries a duration rather than a
  boolean.

In memory on purpose, like ``interactions/pending_ui.py``: a pending request
lives inside one caller's blocked call, and there is nothing to resume if the
process restarts under it.
"""

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum, auto

from crucible.approvals.card_answers import CardAnswerError, checked_answers
from crucible.ports.chat.types import CHANGE_INPUTS_VALUE, Form

logger = logging.getLogger(__name__)

# Marks a click as an answer to a request for authorization, and carries which
# one. It rides in the action context, so the receiver routes without a store
# lookup. Distinct from the widget/pending-UI token: that one is answered by the
# conversation and leaves nothing behind.
APPROVAL_KEY = "approval"

# The values the controls send back.
ANSWER_ONCE = "once"
ANSWER_DENY = "deny"
ANSWER_GRANT_PREFIX = "grant:"


@dataclass(frozen=True)
class Approval:
    """What a human decided, or what their silence decided for them — the
    card's answer, a yes or a no. ``answers`` are something else: what was
    chosen in the card's fields (``ApprovalCard.inputs``)."""

    allowed: bool
    grant_s: int = 0  # 0 = this call only, no window left behind
    approver: str = ""  # the user id that decided; "" when nobody did
    timed_out: bool = False
    # What the person chose on the card's fields (``ApprovalCard.answers``),
    # checked against them — the field's name and value; empty on a card
    # without fields.
    answers: Mapping[str, str] = field(default_factory=dict)


class ApprovalOutcome(Enum):
    RESOLVED = auto()  # the answer was accepted and the caller is unblocked
    NOT_MINE = auto()  # no such pending request (try the other click handlers)
    NOT_ALLOWED = auto()  # a live request, but this user may not answer it
    # The replica that holds the request did not answer when the click was
    # passed on to it: the request may still wait, so its card stays live.
    UNREACHABLE = auto()
    # An answer to the card's fields that they do not take (an option the
    # field does not have): nothing was decided, the card stays live.
    INVALID = auto()
    # What the card's fields hold was changed (``set_answers``): nothing was
    # decided, the card stays live.
    CHANGED = auto()


@dataclass
class _Pending:
    future: "asyncio.Future[Approval]"
    kind: str
    principal: str
    scopes: tuple[str, ...]
    approvers: frozenset[str]  # empty = whoever is in the conversation
    # The card's fields and what is chosen now; told to ``on_answers`` each
    # time it changes, for the card to be drawn again.
    form: Form | None = None
    answers: dict[str, str] = field(default_factory=dict)
    on_answers: Callable[[Mapping[str, str]], None] | None = None


class PendingApprovals:
    """The requests currently waiting on a human."""

    def __init__(self) -> None:
        self._by_token: dict[str, _Pending] = {}

    def register(
        self,
        token: str,
        *,
        kind: str,
        principal: str,
        scopes: tuple[str, ...],
        approvers: frozenset[str] = frozenset(),
        form: Form | None = None,
        answers: Mapping[str, str] | None = None,
        on_answers: Callable[[Mapping[str, str]], None] | None = None,
    ) -> "asyncio.Future[Approval]":
        """Start waiting. The approver set is captured per request rather than
        read at resolve time, so editing the configuration mid-flight cannot
        widen a question that was already asked. ``form``: the fields the card
        asks with, starting at ``answers``."""
        future: asyncio.Future[Approval] = asyncio.get_running_loop().create_future()
        self._by_token[token] = _Pending(
            future, kind, principal, scopes, approvers, form=form, answers=dict(answers or {}), on_answers=on_answers,
        )
        return future

    def discard(self, token: str) -> None:
        """Drop a token without resolving — the post failed, or the wait timed
        out and the caller has already given up."""
        self._by_token.pop(token, None)

    def pending(self, token: str) -> bool:
        return token in self._by_token

    def principal(self, token: str) -> str | None:
        """On whose behalf the waiting request was raised (the agent, for a
        tool call), or None when nothing waits for ``token``."""
        entry = self._by_token.get(token)
        return entry.principal if entry is not None else None

    def may_answer(self, token: str, user_id: str) -> bool:
        """Whether the request is waiting and this person is among those it was
        addressed to (anyone, when it named nobody) — what a gateway asks before
        showing the card, the way ``resolve`` judges the click."""
        entry = self._by_token.get(token)
        return entry is not None and (not entry.approvers or user_id in entry.approvers)

    def form_of(self, token: str) -> Form | None:
        """The waiting card's fields, each holding what is chosen now — what a
        gateway opens when the person asks to change them; None when nothing
        waits for ``token`` or its card has no fields."""
        entry = self._by_token.get(token)
        if entry is None or entry.form is None:
            return None
        return replace(entry.form, fields=tuple(
            replace(f, value=entry.answers.get(f.name, f.value)) for f in entry.form.fields
        ))

    def set_answers(self, token: str, answers: Mapping[str, object], user_id: str) -> ApprovalOutcome:
        """Change what is chosen on a waiting card's fields — a person who
        may answer it, with answers its fields take; nothing is decided."""
        entry = self._by_token.get(token)
        if entry is None or entry.form is None or entry.future.done():
            return ApprovalOutcome.NOT_MINE
        if not self._may(entry, token, user_id):
            return ApprovalOutcome.NOT_ALLOWED
        try:
            entry.answers = checked_answers(entry.form, answers, start=entry.answers)
        except CardAnswerError as exc:
            logger.info("approval %s: answers refused: %s", token[:8], exc)
            return ApprovalOutcome.INVALID
        logger.info("approval %s: %s changed %s", token[:8], user_id or "somebody", ", ".join(sorted(answers)))
        if entry.on_answers is not None:
            entry.on_answers(dict(entry.answers))
        return ApprovalOutcome.CHANGED

    def resolve(
        self, token: str, value: str, user_id: str, *, answers: Mapping[str, object] | None = None,
    ) -> ApprovalOutcome:
        """Answer a waiting request from a click; ``answers``, answers to its
        card's fields given with it (a program's one-step answer)."""
        entry = self._by_token.get(token)
        if value == CHANGE_INPUTS_VALUE and entry is not None:
            # The control that opens a card's form is not an answer (a gateway
            # opens the form on it): nothing is decided.
            return ApprovalOutcome.INVALID
        if entry is None:
            return ApprovalOutcome.NOT_MINE
        if not self._may(entry, token, user_id):
            return ApprovalOutcome.NOT_ALLOWED
        answer = decide(value, user_id)
        if answer.allowed and entry.form is not None:
            # Every field answered as it takes, the ones changed with the
            # click over what was chosen before it.
            try:
                chosen = checked_answers(entry.form, answers or {}, start=entry.answers)
                checked_answers(entry.form, chosen, start={})
            except CardAnswerError as exc:
                logger.info("approval %s: answers refused: %s", token[:8], exc)
                return ApprovalOutcome.INVALID
            answer = replace(answer, answers=chosen)
        self._by_token.pop(token, None)
        if entry.future.done():
            return ApprovalOutcome.NOT_MINE
        entry.future.set_result(answer)
        return ApprovalOutcome.RESOLVED

    @staticmethod
    def _may(entry: _Pending, token: str, user_id: str) -> bool:
        if entry.approvers and user_id not in entry.approvers:
            logger.warning(
                "approval %s (%s): %s may not answer for %s (%s)",
                token[:8], entry.kind, user_id or "an anonymous click", entry.principal,
                ", ".join(entry.scopes),
            )
            return False
        return True


def decide(value: str, user_id: str) -> Approval:
    """Decode a control's value. Anything unrecognized is a refusal: a malformed
    payload must never be the thing that authorizes something."""
    if value == ANSWER_ONCE:
        return Approval(allowed=True, approver=user_id)
    if value.startswith(ANSWER_GRANT_PREFIX):
        try:
            seconds = int(value[len(ANSWER_GRANT_PREFIX) :])
        except ValueError:
            return Approval(allowed=False, approver=user_id)
        return Approval(allowed=seconds > 0, grant_s=max(seconds, 0), approver=user_id)
    return Approval(allowed=False, approver=user_id)
