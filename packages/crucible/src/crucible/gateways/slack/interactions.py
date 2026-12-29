# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The interactive half of a Slack app: clicks, modal submissions, message
shortcuts and slash commands, delivered over Socket Mode and routed to the
neutral InteractionDispatcher — the same brain the Mattermost HTTP receiver
feeds, here over the WebSocket the app already holds.

On its own, deliberately. A gateway composes this beside its message handling;
an application that runs no agents (the secret broker) uses this alone, and
must not be handed a sink, a directory or a loop guard it has no use for.

A click, a submission or a screen's command the application's admission does
not admit (``ClickNotAdmitted``) did nothing: the person is whispered the
verdict, its link a button, and the card keeps its buttons.
"""

import logging
import re
from collections.abc import Awaitable, Callable

from slack_bolt.async_app import AsyncApp
from slack_sdk.errors import SlackApiError
from slack_sdk.webhook.async_client import AsyncWebhookClient

from crucible.approvals import ApprovalOutcome, decide, verdict_of
from crucible.approvals.controls import answers_said
from crucible.gateways.dispatch import GatewayDispatcher
from crucible.gateways.handle import DEFAULT_COMMAND_SHORTCUT_PREFIX
from crucible.gateways.slack.client import MESSAGE_ID_SEP, WHISPER_LINK_ACTION_ID
from crucible.gateways.slack.events import conversation_of, is_direct_channel
from crucible.gateways.slack.rendering import (
    FORM_CALLBACK,
    WIDGET_ACTION_PREFIX,
    chosen_label,
    decode_action,
    decode_approval,
    decode_click,
    decode_screen,
    extract_submission,
    picked_kind,
)
from crucible.interactions.callbacks import CardFormState
from crucible.interactions.results import ActionResult
from crucible.ports.admission import ClickNotAdmitted, ClickOrigin
from crucible.ports.chat.client import ChatClient, WhisperedNotices
from crucible.ports.chat.gateway import GATEWAY_SLACK
from crucible.ports.chat.types import (
    AGENT_UNAVAILABLE_TEXT,
    BUTTONS_RETIRED_TEXT,
    CARD_INPUTS_GONE_TEXT,
    CARD_INPUTS_INVALID_TEXT,
    CARD_OVER_TEXT,
    CHANGE_INPUTS_VALUE,
    CLICK_UNREACHABLE_TEXT,
    COMMAND_ACK_TEXT,
    KIND_CHANNEL,
    KIND_DM,
    NOT_AN_APPROVER_TEXT,
    ConversationRef,
)

logger = logging.getLogger(__name__)


def _whispered(body: dict) -> bool:
    """Whether Slack shows the clicked message to the clicker alone (an
    ephemeral message: the payload's container says so)."""
    return bool((body.get("container") or {}).get("is_ephemeral"))


async def _replace_from_click(webhook: AsyncWebhookClient, text: str) -> None:
    """Rewrite the message a click came from through the click's response URL
    — the one way to a message Slack shows to one person alone. Best-effort:
    the URL is good for half an hour and a handful of uses."""
    try:
        await webhook.send(text=text, blocks=[], replace_original=True)
    except Exception:
        logger.debug("response_url rewrite failed", exc_info=True)


# Shown on the clicked message once its buttons are stripped. Slack doesn't retire
# interactive elements via the ack (unlike Mattermost's callback response), so the
# gateway updates the message itself.
_CHOSE_PREFIX = "Selected: "

# What a slash command's `respond` looks like from here: text in, an ephemeral
# answer to whoever typed the command.
Respond = Callable[[str], Awaitable[object]]


class SlackInteractions:
    """Clicks, submits, shortcuts and slash commands of one Slack app."""

    def __init__(
        self,
        app: AsyncApp,
        dispatcher: GatewayDispatcher,
        poster: ChatClient,
        *,
        agent: str,
        command_prefix: str = DEFAULT_COMMAND_SHORTCUT_PREFIX,
        dm_thread: bool = False,
        check_direct_message: bool = False,
        webhooks: Callable[[str], AsyncWebhookClient] = AsyncWebhookClient,
    ) -> None:
        self._app = app
        self._dispatcher = dispatcher
        self._webhooks = webhooks  # opens a click's response URL
        self._dm_thread = dm_thread  # a top-level DM message is answered in a thread under it
        self._poster = poster  # opens modals on a form-open click (same account)
        self._agent = agent  # our own name; a command names the agent to run
        # Which message shortcuts are commands, and where the command name starts.
        # Empty = every shortcut is a command and its callback id IS the name.
        self._command_prefix = command_prefix
        # Whether a command said to come from a direct message is checked to
        # come from the agent's own (``conversations.info``, which needs the
        # ``im:read`` scope). Off, any direct message counts as the agent's —
        # all the payload says, and enough for an app with no personal screen.
        self._check_direct_message = check_direct_message
        self._direct_partners: dict[str, str] = {}  # direct channel id -> the person in it, from the app's side

    def register(self) -> None:
        # One handler for every engine widget (action ids share a prefix).
        self._app.action(re.compile(f"^{WIDGET_ACTION_PREFIX}"))(self._on_action)
        # The link button of a whispered notice opens its URL in the person's
        # browser; the click Slack reports beside that is acked and nothing more.
        self._app.action(WHISPER_LINK_ACTION_ID)(self._on_whisper_link)
        self._app.view(FORM_CALLBACK)(self._on_view)
        # Message shortcuts are the thread-aware command entry (Slack forbids
        # custom slash commands in threads); one handler for the whole family.
        # escape(): the prefix is configuration, not a pattern.
        self._app.shortcut(re.compile(f"^{re.escape(self._command_prefix)}"))(self._on_shortcut)
        # Slash commands are the entry everywhere ELSE: a channel, a direct
        # message. Every command the app declares lands here; which ones exist
        # is the app's configuration, not ours.
        self._app.command(re.compile(r"^/"))(self._on_command)

    # -- bolt entry points: ack within 3s, then do the work ---------------------

    async def _on_action(self, ack, body: dict) -> None:
        await ack()
        try:
            await self.handle_action(body)
        except Exception:
            logger.exception("failed to handle Slack block action")

    async def _on_whisper_link(self, ack) -> None:
        await ack()

    async def _on_view(self, ack, body: dict) -> None:
        await ack()
        try:
            await self.handle_view(body)
        except Exception:
            logger.exception("failed to handle Slack view submission")

    async def _on_shortcut(self, ack, body: dict) -> None:
        await ack()  # Slack demands an ack within 3s; the turn runs after it
        try:
            self.handle_shortcut(body)
        except Exception:
            logger.exception("failed to handle Slack shortcut")

    async def _on_command(self, ack, body: dict, respond) -> None:
        await ack()
        try:
            await self.handle_command(body, respond)
        except Exception:
            logger.exception("failed to handle Slack slash command")

    # -- clicks ---------------------------------------------------------------------

    async def handle_action(self, body: dict) -> None:
        actions = body.get("actions") or []
        if not actions:
            return
        user = body.get("user") or {}
        action_id, data = decode_click(actions[0])
        channel = (body.get("channel") or {}).get("id", "")
        thread = str((body.get("message") or {}).get("thread_ts") or "")
        origin = ClickOrigin(
            user_id=user.get("id", ""), gateway=GATEWAY_SLACK,
            username=user.get("username", "") or user.get("name", ""),
            channel_id=channel, thread_root_id=thread, action_id=action_id,
        )
        try:
            await self._route_click(body, actions[0], origin, data)
        except ClickNotAdmitted as refused:
            # Nothing was done: the card keeps its buttons for after the
            # person is admitted, and the verdict is theirs alone.
            await self._tell_not_admitted(refused, origin.user_id, _click_place(channel, thread))

    async def _route_click(self, body: dict, action: dict, origin: ClickOrigin, data: str) -> None:
        token, form_token, value = decode_action(action)
        user_id = origin.user_id
        approval = decode_approval(action)
        if approval and value == CHANGE_INPUTS_VALUE:
            # Not an answer: the person would change what the card's fields
            # hold — the form opens now, while the click's trigger lives.
            await self._open_card_form(body, approval, origin)
            return
        if approval:
            # A request for AUTHORIZATION — a credential, a gated tool call —
            # addressed to named people (the broker's approvers; the person who
            # asked the agent, or TOOL_APPROVERS) and refusing everybody else.
            # Not to be confused with the Allow/Block further down, the
            # blocking confirm anyone in the conversation answers.
            #
            # The broker rewrites its own card once it has the answer, so the
            # buttons are stripped from here only when the click landed on a
            # request that no longer exists.
            #
            # A card shown to the clicker alone (ephemeral) is kept by nobody:
            # the broker's rewrite cannot reach it, and it runs wherever the
            # turn runs — not necessarily here. The one way to the card is the
            # URL this click offers, so this click is what tells the person:
            # the verdict in place of the card, or that the question is over.
            whispered = _whispered(body)
            response_url = str(body.get("response_url") or "")
            outcome = await self._dispatcher.resolve_approval(
                approval, value, user_id, gateway=GATEWAY_SLACK, origin=origin,
            )
            if outcome is ApprovalOutcome.NOT_MINE:
                if whispered and response_url:
                    await _replace_from_click(self._webhooks(response_url), CARD_OVER_TEXT)
                else:
                    await self._strip_buttons(body, BUTTONS_RETIRED_TEXT)
            elif outcome is ApprovalOutcome.RESOLVED and whispered and response_url:
                _, words = verdict_of(decide(value, user_id))
                await _replace_from_click(self._webhooks(response_url), words)
            elif outcome is ApprovalOutcome.UNREACHABLE:
                await self._whisper(body, CLICK_UNREACHABLE_TEXT)  # the card stays live
            elif outcome is ApprovalOutcome.INVALID:
                await self._whisper(body, CARD_INPUTS_INVALID_TEXT)  # nothing decided; the card stays live
            elif outcome is ApprovalOutcome.NOT_ALLOWED:
                # Told off privately; the card stays live for the person it is
                # addressed to — the same answer the HTTP receiver gives.
                await self._whisper(body, NOT_AN_APPROVER_TEXT)
            return
        screen, state = decode_screen(action)
        if screen:
            # An engine screen: redraw the message it came from, no turn.
            redrawn = await self._dispatcher.redraw_screen(
                state, value, post_id=self._message_id(body), user_id=user_id, origin=origin,
            )
            if redrawn is not None and redrawn.private_note:
                await self._whisper(body, redrawn.private_note)  # the clicker alone
            return
        if form_token:
            # The button deliberately SURVIVES the open: a modal closed without
            # submitting can then be reopened. It is retired when the form is
            # answered (InteractionDispatcher.submit_form) or when its click finds
            # nothing left to open.
            if not await self._open_modal(body, form_token, origin):
                await self._strip_buttons(body, BUTTONS_RETIRED_TEXT)
            return
        # A blocking mid-turn request: ask_user_confirm, or the confirmation
        # gate in front of a tool call. Addressed to the conversation, so any
        # click that carries the token answers it.
        if not await self._dispatcher.resolve_pending(token, value, origin=origin):
            # Slack names the element that fired, so a picker's id is resolvable.
            await self._dispatcher.consume_action(
                token, value, user_id, pick=picked_kind(action), action_id=origin.action_id, data=data,
                origin=origin,
            )
        # Slack won't retire the buttons on its own — strip them off the message so a
        # fire-and-forget widget can't be clicked twice. What it says was chosen
        # is the control's label — what the person saw — not the agent's value.
        await self._strip_buttons(body, f"{_CHOSE_PREFIX}{chosen_label(action) or value}")

    # -- commands -------------------------------------------------------------------

    def handle_shortcut(self, body: dict) -> None:
        """A message shortcut runs a command in the conversation of the message it
        was invoked on — the thread if there is one, else the message itself (which
        is what a reply would start). The callback id names the command."""
        command = str(body.get("callback_id", "")).removeprefix(self._command_prefix)
        if not command:
            return
        message = body.get("message") or {}
        channel_id = (body.get("channel") or {}).get("id", "")
        user = body.get("user") or {}
        ts = str(message.get("ts") or "")
        thread_ts = str(message.get("thread_ts") or "")
        # Same conversation rule as an inbound message (slack/events.py); the
        # shortcut payload carries no channel type, so the id says what it is.
        conversation_id, kind, thread_root = conversation_of(
            ts, thread_ts, channel_id, is_dm=is_direct_channel(channel_id), dm_thread=self._dm_thread,
        )
        if not conversation_id:
            logger.warning("shortcut %s: no conversation in the payload", command)
            return
        self._dispatcher.invoke_command(
            self._agent,
            gateway=GATEWAY_SLACK,
            channel_id=channel_id,
            conversation_id=conversation_id,
            kind=kind,
            thread_root_id=thread_root,
            text=f"/{command}",
            user_id=user.get("id", ""),
            username=user.get("username", "") or user.get("name", ""),
        )

    async def handle_command(self, body: dict, respond: Respond) -> None:
        """A slash command: the mirror of the HTTP receiver's `/command` route.
        A screen that owns the command is drawn by the engine, no model
        involved; anything else is a turn of the agent. Either way the only
        answer that belongs to the command itself is a private one — a refusal,
        or the receipt — and `respond` is exactly that."""
        command = str(body.get("command", "")).lstrip("/")
        if not command:
            return
        channel_id = str(body.get("channel_id", ""))
        # A command carries no thread (Slack forbids them there), so it runs as
        # the channel's own conversation — or the direct message's, when it is
        # the agent's own direct message and not one between two people.
        user_id = str(body.get("user_id", ""))
        direct = body.get("channel_name") == "directmessage" and await self._direct_with_agent(channel_id, user_id)
        kind = KIND_DM if direct else KIND_CHANNEL
        try:
            opened = await self._dispatcher.open_screen(
                self._agent, command,
                channel_id=channel_id, conversation_id=channel_id,
                kind=kind, user_id=user_id, gateway=GATEWAY_SLACK,
            )
        except ClickNotAdmitted as refused:
            await self._tell_not_admitted(refused, user_id, _click_place(channel_id, ""))
            return
        if opened.owned:
            if opened.answer:
                await respond(opened.answer)
            return
        text = f"/{command} {body.get('text', '')}".strip()
        result = self._dispatcher.invoke_command(
            self._agent,
            gateway=GATEWAY_SLACK,
            channel_id=channel_id,
            conversation_id=channel_id,
            kind=kind,
            text=text,
            user_id=user_id,
            username=str(body.get("user_name", "")),
        )
        if result is ActionResult.UNAVAILABLE:
            logger.warning("command %s: agent %s has no live presence", command, self._agent)
            await respond(AGENT_UNAVAILABLE_TEXT)
            return
        await respond(COMMAND_ACK_TEXT)

    async def _direct_with_agent(self, channel_id: str, user_id: str) -> bool:
        """Whether the direct message a command was typed in is this app's
        with the person who typed it. The payload says only that it is *a*
        direct message; one between two people, or with another app, is the
        same word there, and a screen that shows a person their own things
        (``direct_only``) must not open in it. ``conversations.info`` answers
        for a direct message the app is in and names the other party *from
        the app's side* — the person; one the app is not in is not found, and
        a group direct message names nobody. So the agent's own is the one
        whose other party is the person who typed the command. Asked once per
        channel: a direct message does not change hands."""
        if not self._check_direct_message:
            return True
        partner = self._direct_partners.get(channel_id)
        if partner is None:
            try:
                resp = await self._app.client.conversations_info(channel=channel_id)
            except SlackApiError:
                logger.warning("conversations_info %s failed; the command is not taken as a direct message", channel_id, exc_info=True)
                return False
            channel = resp.get("channel") or {}
            partner = str(channel.get("user") or "")
            self._direct_partners[channel_id] = partner
        return partner == user_id != ""

    # -- modals and message surgery -------------------------------------------------

    async def _open_modal(self, body: dict, form_token: str, origin: ClickOrigin) -> bool:
        form = await self._dispatcher.load_form(form_token, origin=origin)
        if form is None:
            return False
        trigger = body.get("trigger_id", "")
        if not trigger:
            return False
        try:
            await self._poster.open_dialog(trigger, form.form, submit_url="", state=form_token)
        except Exception:
            logger.exception("failed to open Slack modal for form %s", form_token[:8])
            return False
        return True

    async def _open_card_form(self, body: dict, token: str, origin: ClickOrigin) -> None:
        user_id = origin.user_id
        channel = str((body.get("channel") or {}).get("id") or "")
        thread = str((body.get("message") or {}).get("thread_ts") or (body.get("container") or {}).get("thread_ts") or "")
        opened = await self._dispatcher.card_form(token, user_id, gateway=GATEWAY_SLACK)
        trigger = str(body.get("trigger_id") or "")
        if opened is None or not trigger:
            await self._whisper(body, CARD_INPUTS_GONE_TEXT if opened is None else AGENT_UNAVAILABLE_TEXT)
            return
        state = CardFormState(token, opened.agent, whispered=_whispered(body), channel_id=channel, thread_root_id=thread)
        try:
            await self._poster.open_dialog(trigger, opened.form, submit_url="", state=state.encode())
        except Exception:
            logger.exception("card %s: failed to open its form", token[:8])
            await self._whisper(body, AGENT_UNAVAILABLE_TEXT)

    async def _card_form_submitted(self, card: CardFormState, submission: dict, origin: ClickOrigin) -> None:
        """A card's form came back: what is chosen changes, nothing is decided.
        The card is drawn again by whoever asked it; one shown to this person
        alone cannot be, so they are told what they chose — and told when the
        answer was not taken."""
        user_id = origin.user_id
        where = ConversationRef(card.channel_id, card.thread_root_id or card.channel_id, "", card.thread_root_id)
        try:
            outcome = await self._dispatcher.set_card_answers(
                card.token, submission, user_id, gateway=GATEWAY_SLACK, origin=origin,
            )
        except ClickNotAdmitted as refused:
            await self._tell_not_admitted(refused, user_id, where if card.channel_id else None)
            return
        text = ""
        if outcome is ApprovalOutcome.INVALID:
            text = CARD_INPUTS_INVALID_TEXT
        elif outcome is not ApprovalOutcome.CHANGED:
            text = CARD_INPUTS_GONE_TEXT
        elif card.whispered:
            opened = await self._dispatcher.card_form(card.token, user_id, gateway=GATEWAY_SLACK)
            text = answers_said(opened.form, submission) if opened is not None else ""  # as the card now holds them
        if text and card.channel_id and isinstance(self._poster, WhisperedNotices):
            try:
                await self._poster.whisper_notice(where, user_id, text)
            except Exception:
                logger.warning("card %s: could not tell %s what they chose", card.token[:8], user_id, exc_info=True)

    async def handle_view(self, body: dict) -> None:
        view = body.get("view") or {}
        state = view.get("private_metadata", "")
        submission = extract_submission(view.get("state") or {})
        user = body.get("user") or {}
        user_id = user.get("id", "")
        origin = ClickOrigin(
            user_id=user_id, gateway=GATEWAY_SLACK, username=user.get("username", "") or user.get("name", ""),
        )
        card = CardFormState.decode(state)
        if card is not None:
            await self._card_form_submitted(card, submission, origin)
            return
        try:
            await self._dispatcher.submit_form(state, submission, cancelled=False, user_id=user_id, origin=origin)
        except ClickNotAdmitted as refused:
            # A view names no channel: the form's own conversation is where
            # the person is told. The form stays pending, its button live.
            await self._tell_not_admitted(refused, user_id, None)

    @staticmethod
    def _message_id(body: dict) -> str:
        """The clicked message in the composite form SlackChatClient uses, so a
        screen redraw goes through the neutral update verb."""
        channel = (body.get("channel") or {}).get("id", "")
        ts = (body.get("message") or {}).get("ts", "")
        return f"{channel}{MESSAGE_ID_SEP}{ts}" if channel and ts else ""

    async def _strip_buttons(self, body: dict, text: str) -> None:
        """Best-effort: replace the clicked message's text and drop its interactive
        blocks, so a widget can't be clicked again."""
        channel = (body.get("channel") or {}).get("id", "")
        ts = (body.get("message") or {}).get("ts", "")
        if not (channel and ts):
            return
        try:
            await self._app.client.chat_update(channel=channel, ts=ts, text=text, blocks=[])
        except Exception:
            logger.debug("could not strip buttons off %s/%s", channel, ts, exc_info=True)

    async def _tell_not_admitted(
        self, refused: ClickNotAdmitted, user_id: str, where: ConversationRef | None
    ) -> None:
        """The verdict to the clicker alone, where the card is — the place the
        click came from, else the one the engine knows for the card (a view
        names no channel) — with its link as a button, as a message that was
        not admitted is answered."""
        ref = where or refused.ref
        verdict = refused.verdict
        if ref is None or not ref.channel_id or not user_id:
            logger.warning("a click by %s was not admitted and could not be told so", user_id or "nobody")
            return
        if isinstance(self._poster, WhisperedNotices):
            try:
                await self._poster.whisper_notice(
                    ref, user_id, verdict.text, code=verdict.code, link=verdict.link, label=verdict.label,
                )
                return
            except Exception:
                logger.warning("could not whisper to %s that a click was not admitted", user_id, exc_info=True)
        try:
            # The link is the person's alone; without a whisper of the
            # client's it is not delivered.
            await self._app.client.chat_postEphemeral(channel=ref.channel_id, user=user_id, text=verdict.text)
        except Exception:
            logger.debug("could not whisper to %s in %s", user_id, ref.channel_id, exc_info=True)

    async def _whisper(self, body: dict, text: str) -> None:
        """A word only the clicker sees, in the channel they clicked in."""
        channel = (body.get("channel") or {}).get("id", "")
        user = (body.get("user") or {}).get("id", "")
        if not (channel and user):
            return
        try:
            await self._app.client.chat_postEphemeral(channel=channel, user=user, text=text)
        except Exception:
            logger.debug("could not whisper to %s in %s", user, channel, exc_info=True)


def _click_place(channel_id: str, thread_ts: str) -> ConversationRef | None:
    """Where a click came from, as a conversation's address — the channel,
    and the thread when the card is in one — or None without a channel."""
    if not channel_id:
        return None
    return ConversationRef(
        channel_id=channel_id, conversation_id=thread_ts or channel_id, message_id="", thread_root_id=thread_ts,
    )
