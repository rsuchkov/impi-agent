"""WsChatClient: the ChatClient over a WsHub, for one agent.

Replies and notices become frames on the owning service's socket (or its
reconnect buffer). Text goes out as-is — Markdown by default; how it renders
is the client service's business. Everything platform-flavored is absent by
design: no reactions, no history backfill, no widgets (agents on this gateway
simply don't declare the ask_user_*/open_form tools)."""

import logging

from crucible.approvals.card import card_markdown
from crucible.ports.chat.types import (
    Action,
    ApprovalCard,
    Card,
    ConversationRef,
    Form,
    OutgoingFile,
    PostSnippet,
    UserProfile,
)

logger = logging.getLogger(__name__)


class WsChatClient:
    def __init__(self, hub, agent: str) -> None:
        self._hub = hub
        self._agent = agent

    async def post_reply(self, ref: ConversationRef, text: str, *, hop_depth: int = 0) -> None:
        # hop_depth is not propagated: frames carry no engine metadata a peer
        # agent could read; the LoopGuard rate window is the loop bound here.
        await self._hub.send(self._agent, ref.conversation_id, "reply", text)

    async def post_notice(self, ref: ConversationRef, text: str, *, code: str = "") -> None:
        # The code rides in the frame: a service is a program, and "timeout" is
        # something it can act on where a sentence is not.
        await self._hub.send(self._agent, ref.conversation_id, "notice", text, code=code)

    async def whisper_notice(
        self, ref: ConversationRef, user_id: str, text: str, *, code: str = "", link: str = "", label: str = "",
    ) -> None:
        # A service's frames reach that service alone, so a notice is private
        # as it is; the link rides beside the text, for the service to show.
        await self._hub.send(self._agent, ref.conversation_id, "notice", text, code=code, link=link, label=label)

    async def post_files(
        self, ref: ConversationRef, files: list[OutgoingFile], *, text: str = "", hop_depth: int = 0
    ) -> None:
        # One frame per file: a service renders each on its own, and a caption
        # rides with the first so it isn't repeated.
        for index, file in enumerate(files):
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

    # -- Interactive widgets: not part of the ws protocol (v1) -----------------

    async def post_actions(
        self,
        ref: ConversationRef,
        text: str,
        actions: list[Action],
        *,
        callback_url: str,
    ) -> str:
        logger.warning(
            "ws agent %s asked to post a widget — unsupported on this gateway; "
            "sending the prompt as plain text", self._agent,
        )
        await self._hub.send(self._agent, ref.conversation_id, "notice", text)
        return ""

    async def post_confirmation(
        self, ref: ConversationRef, card: ApprovalCard, actions: list[Action], *, callback_url: str
    ) -> str:
        # No controls on this transport: the card arrives as its text form, and
        # nobody can answer it here — the same degradation as post_actions.
        logger.warning(
            "ws agent %s asked for a confirmation — unsupported on this gateway; "
            "sending the card as plain text", self._agent,
        )
        await self._hub.send(self._agent, ref.conversation_id, "notice", card_markdown(card))
        return ""

    async def retract(self, post_id: str, text: str) -> None:
        pass

    async def delete_post(self, post_id: str) -> None:
        pass  # nothing was posted to delete (see post_cards)

    async def update_confirmation(
        self, post_id: str, card: ApprovalCard, actions: list[Action] | None = None,
        *, callback_url: str = "",
    ) -> None:
        pass  # nothing was posted to rewrite (see post_confirmation)

    async def post_cards(
        self, ref: ConversationRef, cards: list[Card], *, callback_url: str
    ) -> str:
        logger.warning("ws agent %s asked to post cards — unsupported here", self._agent)
        return ""

    async def update_cards(
        self, post_id: str, cards: list[Card], *, callback_url: str
    ) -> None:
        pass  # no widgets on this gateway, so nothing to redraw

    async def open_dialog(
        self, trigger_id: str, form: Form, *, submit_url: str, state: str
    ) -> None:
        logger.warning(
            "ws agent %s asked to open a form — unsupported on this gateway", self._agent
        )
