# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Doubles for the neutral side of a gateway: the sink a gateway hands messages
to, and the dispatcher it forwards clicks, submissions and commands to. Shared
by the Slack, Mattermost, http and ws tests — none of this is a platform's."""

from crucible.approvals import ApprovalOutcome
from crucible.interactions.screens import Redrawn, ScreenOpened
from crucible.ports.chat.flow import TurnStop


class FakeSink:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit(self, msg, chat) -> None:
        self.submitted.append(msg)


class FakeDispatcher:
    """Answers like the neutral dispatcher would, and writes down every question."""

    def __init__(
        self,
        *,
        form=None,
        pending_ok=False,
        approval=ApprovalOutcome.RESOLVED,
        opened=ScreenOpened(owned=False),
        command_result=None,
        redrawn=Redrawn(),
        card_form=None,
        card_answers=ApprovalOutcome.CHANGED,
    ) -> None:
        self.calls: list = []
        self.quoted: list = []  # what each invoked command pointed at
        self.gateways: list[str] = []  # which gateway each command came through
        self.thread_roots: list[str] = []  # where each command's answer goes, when not the conversation
        self.picks: list[str] = []  # the pick kind of each consumed action
        self.clicks: list[tuple[str, str]] = []  # (action id, data) of each consumed action
        self._form = form
        self._pending_ok = pending_ok
        self._approval = approval
        self._opened = opened
        self._command_result = command_result
        self._redrawn = redrawn
        self.answers: list = []  # the card answers each resolve_approval carried (None for none)
        self._card_form = card_form  # what card_form answers: a CardForm, or None for nothing to change
        self._card_answers = card_answers  # the outcome set_card_answers answers with
        self.stop_command = ""  # a test that maps a reaction to stopping sets it
        self.stopped: list[tuple[str, str]] = []  # (agent, conversation) each stop asked
        self.stop_gateways: list[str] = []
        self.stoppers: list[str] = []  # who asked each stop
        self.stop_result: TurnStop | None = None  # a test that refuses a stop sets one

    async def stop_turn(self, agent, conversation_id, *, gateway="", user_id=""):
        from crucible.ports.chat.flow import TurnStop

        self.stopped.append((agent, conversation_id))
        self.stop_gateways.append(gateway)
        self.stoppers.append(user_id)
        return self.stop_result if self.stop_result is not None else TurnStop.STOPPED

    async def resolve_approval(self, token, value, user_id, *, gateway="", origin, answers=None):
        self.calls.append(("resolve_approval", token, value, user_id))
        self.gateways.append(gateway)
        self.answers.append(answers)
        return self._approval

    async def card_form(self, token, user_id, *, gateway=""):
        self.calls.append(("card_form", token, user_id, gateway))
        return self._card_form

    async def set_card_answers(self, token, answers, user_id, *, gateway="", origin):
        self.calls.append(("set_card_answers", token, dict(answers), user_id, gateway))
        return self._card_answers

    async def may_answer(self, token, user_id, *, gateway=""):
        return True

    async def resolve_pending(self, token, value, *, origin) -> bool:
        self.calls.append(("resolve_pending", token, value))
        return self._pending_ok

    async def consume_action(self, token, value, user_id, *, pick="", action_id="", data="", origin):
        self.calls.append(("consume_action", token, value, user_id))
        self.picks.append(pick)
        self.clicks.append((action_id, data))

    async def load_form(self, form_token, *, origin):
        self.calls.append(("load_form", form_token))
        return self._form

    async def open_screen(self, agent, command, *, channel_id, conversation_id, kind, user_id, gateway=""):
        self.calls.append(("open_screen", agent, command, channel_id, conversation_id, kind, user_id))
        return self._opened

    async def redraw_screen(self, state_raw, value, *, post_id, user_id, origin) -> Redrawn | None:
        self.calls.append(("redraw_screen", state_raw, value, post_id, user_id))
        return self._redrawn

    async def submit_form(self, state, submission, cancelled, user_id, *, origin):
        self.calls.append(("submit_form", state, submission, cancelled, user_id))

    def invoke_command(
        self, agent, *, channel_id, conversation_id, kind, text, user_id, username="", quoted=None,
        gateway: str = "", thread_root_id: str = "",
    ):
        self.calls.append(
            ("invoke_command", agent, channel_id, conversation_id, kind, text, user_id, username)
        )
        self.quoted.append(quoted)
        self.gateways.append(gateway)
        self.thread_roots.append(thread_root_id)
        return self._command_result
