# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""In-process fake of the ChatClient port."""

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


class FakeChat:
    def __init__(self) -> None:
        self.replies: list[tuple[ConversationRef, str]] = []
        self.reply_hops: list[int] = []  # hop_depth of each reply, positionally
        self.notices: list[tuple[ConversationRef, str]] = []
        self.notice_codes: list[str] = []  # beside `notices`, in the same order
        self.posted_confirmations: list[tuple[ConversationRef, ApprovalCard, list[Action]]] = []
        self.updated_confirmations: list[tuple[str, ApprovalCard, list[Action]]] = []
        self.reactions: list[tuple[str, str]] = []  # ("+eyes"/"-eyes", message_id)
        self.thread_posts: dict[str, list[PostSnippet]] = {}  # root_id -> thread
        self.recent_posts: dict[str, list[PostSnippet]] = {}  # channel_id -> history
        self.post_reads: list[tuple[ConversationRef, str]] = []  # (ref, message_id) get_post was asked
        self.posted_actions: list[tuple] = []  # (ref, text, actions, callback_url)
        self.retracted: list[tuple[str, str]] = []  # (post_id, text)
        self.deleted: list[str] = []  # posts the engine removed
        self.posted_cards: list[tuple] = []  # (ref, cards, callback_url)
        self.updated: list[tuple] = []  # (post_id, cards) — screen redraws
        self.dialogs: list[tuple] = []  # (trigger_id, form, submit_url, state)
        self.channel_names: dict[str, str] = {}  # channel_id -> display name
        self.posted_files: list[tuple] = []  # (ref, files, text)
        self.posted_file_hops: list[int] = []  # hop_depth of each files post, positionally

    async def post_reply(self, ref: ConversationRef, text: str, *, hop_depth: int = 0) -> None:
        self.replies.append((ref, text))
        self.reply_hops.append(hop_depth)

    async def post_notice(self, ref: ConversationRef, text: str, *, code: str = "") -> None:
        self.notices.append((ref, text))
        self.notice_codes.append(code)

    async def add_reaction(self, ref: ConversationRef, name: str) -> None:
        self.reactions.append((f"+{name}", ref.message_id))

    async def remove_reaction(self, ref: ConversationRef, name: str) -> None:
        self.reactions.append((f"-{name}", ref.message_id))

    async def get_user_profile(self, user_id: str) -> UserProfile | None:
        return UserProfile(username="alice", display_name="Alice")

    async def resolve_channel(self, channel_id: str) -> str:
        return self.channel_names.get(channel_id, "")

    async def get_thread_posts(self, ref: ConversationRef) -> list[PostSnippet]:
        return self.thread_posts.get(ref.thread_root_id or ref.conversation_id, [])

    async def get_recent_posts(self, channel_id: str, limit: int = 20) -> list[PostSnippet]:
        return self.recent_posts.get(channel_id, [])[-limit:]

    async def get_post(self, ref: ConversationRef, message_id: str) -> PostSnippet | None:
        # The conversation's messages as the fake keeps them: a thread's under
        # its root, any other's under its channel.
        self.post_reads.append((ref, message_id))
        posts = self.thread_posts.get(ref.thread_root_id, []) if ref.thread_root_id else self.recent_posts.get(ref.channel_id, [])
        return next((p for p in posts if p.message_id == message_id), None)

    def format_mention(self, username: str, *, user_id: str = "") -> str:
        return f"@{username}"

    async def post_files(
        self, ref: ConversationRef, files: list[OutgoingFile], *, text: str = "", hop_depth: int = 0
    ) -> None:
        self.posted_files.append((ref, files, text))
        self.posted_file_hops.append(hop_depth)

    async def post_actions(
        self,
        ref: ConversationRef,
        text: str,
        actions: list[Action],
        *,
        callback_url: str,
    ) -> str:
        self.posted_actions.append((ref, text, actions, callback_url))
        return "widget-post-id"

    async def post_confirmation(
        self, ref: ConversationRef, card: ApprovalCard, actions: list[Action], *, callback_url: str
    ) -> str:
        self.posted_confirmations.append((ref, card, actions))
        return f"confirm-{len(self.posted_confirmations)}"

    async def update_confirmation(
        self, post_id: str, card: ApprovalCard, actions: list[Action] | None = None,
        *, callback_url: str = "",
    ) -> None:
        self.updated_confirmations.append((post_id, card, list(actions or [])))

    async def retract(self, post_id: str, text: str) -> None:
        self.retracted.append((post_id, text))

    async def delete_post(self, post_id: str) -> None:
        self.deleted.append(post_id)

    async def post_cards(
        self, ref: ConversationRef, cards: list[Card], *, callback_url: str
    ) -> str:
        self.posted_cards.append((ref, cards, callback_url))
        return "widget-post-id"

    async def update_cards(
        self, post_id: str, cards: list[Card], *, callback_url: str
    ) -> None:
        self.updated.append((post_id, cards))

    async def open_dialog(
        self, trigger_id: str, form: Form, *, submit_url: str, state: str
    ) -> None:
        self.dialogs.append((trigger_id, form, submit_url, state))
