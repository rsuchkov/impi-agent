# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""WsChatClient: the ChatClient over a WsHub, for one agent.

Replies and notices become frames on the owning service's socket (or its
reconnect buffer). Text goes out as-is — Markdown by default; how it renders
is the client service's business. Everything platform-flavored is absent by
design: no reactions, no history backfill.

That is protocol 1. For a service that follows its turns whole (protocol 2,
``WsHub.follows``) whatever the agent posts is an event of the conversation's
journal in the http vocabulary instead — a reply, a notice, a file, and the
cards with live controls: a confirmation, a question, a screen, answered
through the hub's ``action`` frame. A protocol-1 service has no controls: a
card arrives there as its text, and nobody can answer it.

It follows the agent's turns for such a service too (``TurnFollower``): each
turn opens and ends in the journal, its tool activity in between, and the
deltas the service was granted go to it as they come.
"""

import base64
import logging
import uuid

from crucible.approvals.card import card_markdown
from crucible.gateways.journal import (
    EV_ACTIONS,
    EV_CARDS,
    EV_CONFIRMATION,
    EV_CONFIRMATION_UPDATED,
    EV_FILE,
    EV_MESSAGE,
    EV_NOTICE,
    wire_action,
    wire_card,
    wire_cards,
)
from crucible.gateways.ws.turns import WsFollowedTurn
from crucible.ports.chat.types import (
    Action,
    ApprovalCard,
    Card,
    ConversationRef,
    Form,
    IncomingMessage,
    OutgoingFile,
    PostSnippet,
    UserProfile,
)

logger = logging.getLogger(__name__)


class WsChatClient:
    def __init__(self, hub, agent: str) -> None:
        self._hub = hub
        self._agent = agent

    # -- TurnFollower -------------------------------------------------------------

    def follow(self, msg: IncomingMessage, turn_id: str) -> WsFollowedTurn | None:
        return self._hub.follow(self._agent, msg, turn_id)

    def _follows(self, ref: ConversationRef) -> bool:
        return self._hub.follows(ref.conversation_id)

    async def post_reply(self, ref: ConversationRef, text: str, *, hop_depth: int = 0) -> None:
        # hop_depth is not propagated: frames carry no engine metadata a peer
        # agent could read; the LoopGuard rate window is the loop bound here.
        if self._follows(ref):
            self._hub.emit(self._agent, ref.conversation_id, EV_MESSAGE,
                           messageId=uuid.uuid4().hex, format="markdown", text=text)
            return
        await self._hub.send(self._agent, ref.conversation_id, "reply", text)

    async def post_notice(self, ref: ConversationRef, text: str, *, code: str = "") -> None:
        # The code rides in the frame: a service is a program, and "timeout" is
        # something it can act on where a sentence is not.
        if self._follows(ref):
            self._hub.emit(self._agent, ref.conversation_id, EV_NOTICE, code=code, text=text)
            return
        await self._hub.send(self._agent, ref.conversation_id, "notice", text, code=code)

    async def whisper_notice(
        self, ref: ConversationRef, user_id: str, text: str, *, code: str = "", link: str = "", label: str = "",
    ) -> None:
        # A service's frames reach that service alone, but a conversation there
        # may be a room of several people: the person it is for rides in the
        # frame (``for_user_id``), for the service to show it to them alone. The
        # link rides beside the text, for the service to show.
        if self._follows(ref):
            self._hub.emit(self._agent, ref.conversation_id, EV_NOTICE, code=code, text=text,
                           **({"link": link, "label": label} if link else {}),
                           **({"for_user_id": user_id} if user_id else {}))
            return
        await self._hub.send(self._agent, ref.conversation_id, "notice", text, code=code, link=link, label=label,
                             for_user_id=user_id)

    async def post_files(
        self, ref: ConversationRef, files: list[OutgoingFile], *, text: str = "", hop_depth: int = 0
    ) -> None:
        # One frame per file: a service renders each on its own, and a caption
        # rides with the first so it isn't repeated.
        for index, file in enumerate(files):
            if self._follows(ref):
                self._hub.emit(
                    self._agent, ref.conversation_id, EV_FILE, name=file.name, mime=file.mime,
                    data=base64.b64encode(file.data).decode("ascii"), text=text if index == 0 else "",
                )
                continue
            await self._hub.send_file(
                self._agent, ref.conversation_id, file, text=text if index == 0 else ""
            )

    async def add_reaction(self, ref: ConversationRef, name: str) -> None:
        pass  # no reaction concept on this transport

    async def remove_reaction(self, ref: ConversationRef, name: str) -> None:
        pass

    async def get_user_profile(self, user_id: str) -> UserProfile | None:
        return None

    async def resolve_channel(self, channel_id: str) -> str:
        return ""  # a ws conversation is the service's own id, not a channel

    async def get_thread_posts(self, ref: ConversationRef) -> list[PostSnippet]:
        return []  # the engine's own session memory is the only history

    async def get_recent_posts(self, channel_id: str, limit: int = 20) -> list[PostSnippet]:
        return []

    async def get_post(self, ref: ConversationRef, message_id: str) -> PostSnippet | None:
        return None  # the service keeps its messages; the engine keeps none to read

    def format_mention(self, username: str, *, user_id: str = "") -> str:
        return f"@{username}"

    # -- Interactive: live for a service that follows its turns, text otherwise --

    async def post_actions(
        self,
        ref: ConversationRef,
        text: str,
        actions: list[Action],
        *,
        callback_url: str,
    ) -> str:
        if self._follows(ref):
            post_id = uuid.uuid4().hex
            self._hub.turns.hold_post(self._agent, ref.conversation_id, post_id, tuple(actions))
            self._hub.emit(self._agent, ref.conversation_id, EV_ACTIONS,
                           postId=post_id, text=text, actions=[wire_action(a) for a in actions])
            return post_id
        logger.warning(
            "ws agent %s asked to post a widget — its service speaks protocol 1; "
            "sending the prompt as plain text", self._agent,
        )
        await self._hub.send(self._agent, ref.conversation_id, "notice", text)
        return ""

    async def post_confirmation(
        self, ref: ConversationRef, card: ApprovalCard, actions: list[Action], *, callback_url: str
    ) -> str:
        if self._follows(ref):
            # The card as data, as the http journal carries it: the service
            # draws the headline, the diff, the danger and the countdown.
            post_id = uuid.uuid4().hex
            self._hub.turns.hold_post(self._agent, ref.conversation_id, post_id, tuple(actions))
            self._hub.emit(self._agent, ref.conversation_id, EV_CONFIRMATION,
                           postId=post_id, **wire_card(card), actions=[wire_action(a) for a in actions])
            return post_id
        # No controls on protocol 1: the card arrives as its text form, and
        # nobody can answer it there — the same degradation as post_actions.
        logger.warning(
            "ws agent %s asked for a confirmation — its service speaks protocol 1; "
            "sending the card as plain text", self._agent,
        )
        await self._hub.send(self._agent, ref.conversation_id, "notice", card_markdown(card))
        return ""

    async def retract(self, post_id: str, text: str) -> None:
        conversation = self._hub.turns.conversation_of(post_id) if post_id else None
        if conversation is not None:
            self._hub.retire(self._agent, conversation, post_id, text)

    async def delete_post(self, post_id: str) -> None:
        # A journal keeps what was said; the post is reported gone, as a
        # retired one with nothing in its place.
        await self.retract(post_id, "")

    async def update_confirmation(
        self, post_id: str, card: ApprovalCard, actions: list[Action] | None = None,
        *, callback_url: str = "",
    ) -> None:
        conversation = self._hub.turns.conversation_of(post_id) if post_id else None
        if conversation is None:
            return  # nothing was posted to rewrite (protocol 1), or it is gone
        answers = tuple(actions or ())
        # Rewritten with controls, it still asks; with none (a verdict) the
        # post stays known, so a later rewrite still finds it.
        self._hub.turns.hold_post(self._agent, conversation, post_id, answers)
        self._hub.emit(self._agent, conversation, EV_CONFIRMATION_UPDATED,
                       postId=post_id, **wire_card(card), actions=[wire_action(a) for a in answers])

    async def post_cards(
        self, ref: ConversationRef, cards: list[Card], *, callback_url: str
    ) -> str:
        if not self._follows(ref):
            logger.warning("ws agent %s asked to post cards — its service speaks protocol 1", self._agent)
            return ""
        post_id = uuid.uuid4().hex
        self._cards(ref.conversation_id, post_id, cards)
        return post_id

    async def update_cards(
        self, post_id: str, cards: list[Card], *, callback_url: str
    ) -> None:
        conversation = self._hub.turns.conversation_of(post_id) if post_id else None
        if conversation is not None:
            self._cards(conversation, post_id, cards)

    def _cards(self, conversation: str, post_id: str, cards: list[Card]) -> None:
        self._hub.turns.hold_post(self._agent, conversation, post_id, tuple(a for c in cards for a in c.actions))
        self._hub.emit(self._agent, conversation, EV_CARDS, postId=post_id, cards=wire_cards(cards))

    async def open_dialog(
        self, trigger_id: str, form: Form, *, submit_url: str, state: str
    ) -> None:
        logger.warning(
            "ws agent %s asked to open a form — unsupported on this gateway", self._agent
        )
