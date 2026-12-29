# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""MattermostChatClient: the ChatClient implementation over AsyncTypedDriver."""

import logging
import re
from dataclasses import replace
from typing import Any, BinaryIO, cast

from mattermostautodriver import AsyncTypedDriver
from mattermostautodriver.exceptions import (
    InvalidOrMissingParameters,
    NotEnoughPermissions,
    ResourceNotFound,
)

from crucible.approvals.card import card_answers_markdown, card_markdown
from crucible.approvals.controls import change_inputs_action
from crucible.charts import replace_charts
from crucible.gateways.mattermost.dialogs import build_dialog
from crucible.gateways.mattermost.events import (
    ATTACHMENT_POST_TYPE,
    PROPS_KEY,
    post_text,
    post_time,
)
from crucible.interactions.callbacks import THREAD_KEY, WHISPERED_KEY
from crucible.ports.chat.admin import ChannelMember
from crucible.ports.chat.client import WHISPER_LINK_LABEL
from crucible.ports.chat.types import (
    ACTION_CHANNEL_SELECT,
    ACTION_SELECT,
    ACTION_USER_SELECT,
    PICKER_KINDS,
    STEP_DONE,
    STEP_FAILED,
    STEP_RUNNING,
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

# Neutral action kinds that Mattermost draws as a message menu, and what IT calls
# them: an attachment action is a "button" or a "select", and a select is fed
# either by our options or by a server-side data source.
_MENU_KINDS = frozenset({ACTION_SELECT, *PICKER_KINDS})
_MM_MENU = "select"
_MM_BUTTON = "button"
_MM_DATA_SOURCES = {ACTION_USER_SELECT: "users", ACTION_CHANNEL_SELECT: "channels"}
# The id of a card posted to one person alone (whisper_confirmation)
# carries this mark: Mattermost keeps no such post, so a rewrite by its id
# is refused by the API and fails in a click's reply alike — the mark is how
# the verbs that rewrite know to leave it.
_WHISPERED_PREFIX = "whispered:"


def chunk_text(text: str, limit: int) -> list[str]:
    """Split into <=limit chunks, preferring paragraph then line boundaries."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 2:  # no good paragraph break — try a line break
            cut = window.rfind("\n")
        if cut < limit // 2:  # still nothing usable — hard cut
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks


def _snippet_text(post: dict) -> str:
    """A replayed post's text; a file-only post is described by its files, which
    the post metadata names (the bytes are not fetched for history)."""
    message = post_text(post)
    if message:
        return message
    files = (post.get("metadata") or {}).get("files")
    names = [
        str(info.get("name") or "")
        for info in files or []
        if isinstance(info, dict) and info.get("name")
    ]
    return f"[files: {', '.join(names)}]" if names else "[shared a file]"


class MattermostChatClient:
    """Posts as the agent's own bot account (markdown is native in MM)."""

    def __init__(self, driver: AsyncTypedDriver, *, max_post_chars: int = 4000) -> None:
        self._driver = driver
        self._max_post_chars = max_post_chars
        self._usernames: dict[str, str] = {}  # user_id -> username cache
        self._team_id: str = ""  # resolved lazily from the agent's memberships

    @property
    def _own_user_id(self) -> str:
        return self._driver.client.userid or ""

    async def post_reply(self, ref: ConversationRef, text: str, *, hop_depth: int = 0) -> None:
        # Stamp our hop depth so other agents reading this post account for the
        # cascade; chunked replies all carry it (harmless on the extra chunks).
        props = {PROPS_KEY: {"depth": hop_depth}} if hop_depth else None
        # Mattermost draws no chart: a chart block goes as its title and the
        # table of its numbers, which Mattermost does draw.
        for chunk in chunk_text(replace_charts(text), self._max_post_chars):
            await self._driver.posts.create_post(
                channel_id=ref.channel_id,
                message=chunk,
                root_id=ref.thread_root_id or None,
                props=props,
            )

    async def post_notice(self, ref: ConversationRef, text: str, *, code: str = "") -> None:
        # Same transport as post_reply; the verb split keeps the port's
        # "verbatim system text" semantics available to richer adapters.
        await self.post_reply(ref, text)

    async def post_files(
        self, ref: ConversationRef, files: list[OutgoingFile], *, text: str = "", hop_depth: int = 0
    ) -> None:
        # Upload first, then one post referencing them all — Mattermost allows up
        # to 5 file ids per post, which is also the engine's per-call limit.
        file_ids: list[str] = []
        for file in files:
            # The driver forwards this straight to httpx as the multipart body,
            # where a (name, bytes, type) tuple is how a filename is set — its own
            # annotation (a file object) is narrower than what it passes on.
            part = cast(BinaryIO, (file.name, file.data, file.mime))
            uploaded = await self._driver.files.upload_file(
                files=part, channel_id=ref.channel_id
            )
            infos = (uploaded or {}).get("file_infos") or []
            file_ids += [info["id"] for info in infos if info.get("id")]
        if not file_ids:
            raise RuntimeError("Mattermost accepted no file")
        await self._driver.posts.create_post(
            channel_id=ref.channel_id,
            message=text,
            root_id=ref.thread_root_id or None,
            file_ids=file_ids,
            props={PROPS_KEY: {"depth": hop_depth}} if hop_depth else None,
        )

    async def add_reaction(self, ref: ConversationRef, name: str) -> None:
        try:
            await self._driver.reactions.save_reaction(
                {
                    "user_id": self._own_user_id,
                    "post_id": ref.message_id,
                    "emoji_name": name,
                }
            )
        except Exception:  # reactions are cosmetic — never fail a turn over one
            logger.debug("add_reaction %r failed", name, exc_info=True)

    async def remove_reaction(self, ref: ConversationRef, name: str) -> None:
        try:
            await self._driver.reactions.delete_reaction(
                self._own_user_id, ref.message_id, name
            )
        except Exception:
            logger.debug("remove_reaction %r failed", name, exc_info=True)

    async def get_user_profile(self, user_id: str) -> UserProfile | None:
        try:
            user = await self._driver.users.get_user(user_id)
        except Exception:
            logger.warning("get_user %s failed", user_id, exc_info=True)
            return None
        display = (
            user.get("nickname")
            or f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()
            or user.get("username", "")
        )
        return UserProfile(
            username=user.get("username", ""),
            display_name=display,
            is_bot=bool(user.get("is_bot")),
            email=user.get("email") or "",
        )

    async def resolve_channel(self, channel_id: str) -> str:
        try:
            channel = await self._driver.channels.get_channel(channel_id)
        except Exception:
            logger.warning("get_channel %s failed", channel_id, exc_info=True)
            return ""
        return channel.get("display_name") or channel.get("name", "")

    async def get_thread_posts(self, ref: ConversationRef) -> list[PostSnippet]:
        root_id = ref.thread_root_id or ref.conversation_id
        try:
            data = await self._driver.posts.get_post_thread(root_id)
        except Exception:
            logger.warning("get_post_thread %s failed", root_id, exc_info=True)
            return []
        return await self._to_snippets(data)

    async def get_recent_posts(self, channel_id: str, limit: int = 20) -> list[PostSnippet]:
        try:
            data = await self._driver.posts.get_posts_for_channel(
                channel_id, per_page=limit
            )
        except Exception:
            logger.warning("get_posts_for_channel %s failed", channel_id, exc_info=True)
            return []
        return await self._to_snippets(data)

    async def get_post(self, ref: ConversationRef, message_id: str) -> PostSnippet | None:
        if not message_id:
            return None
        try:
            post = await self._driver.posts.get_post(message_id)
        except (ResourceNotFound, InvalidOrMissingParameters, NotEnoughPermissions):
            # No such post, an id that is none, or one the bot may not read.
            return None
        if not isinstance(post, dict) or post.get("channel_id") != ref.channel_id:
            return None
        root = ref.thread_root_id
        # A thread's conversation holds the thread: its root and its replies.
        if root and message_id != root and post.get("root_id") != root:
            return None
        snippets = await self._to_snippets({"posts": {message_id: post}})
        return snippets[0] if snippets else None

    async def _to_snippets(self, data: dict) -> list[PostSnippet]:
        """Posts payload ({order, posts}) -> chronological snippets, no system posts.

        A post that says something only in its attachments (an integration's)
        is replayed by what they say. A post with files but no text is still a
        message someone sent (a shared photo), so it is replayed as a line
        naming the files rather than dropped."""
        posts = [
            post
            for post in (data.get("posts") or {}).values()
            if isinstance(post, dict)
            and (post.get("type") or "") in ("", ATTACHMENT_POST_TYPE)
            and (post_text(post) or post.get("file_ids"))
        ]
        posts.sort(key=lambda post: post.get("create_at", 0))
        return [
            PostSnippet(
                message_id=post.get("id", ""),
                username=await self._username(post.get("user_id", "")),
                text=_snippet_text(post),
                timestamp=post_time(post),
                user_id=post.get("user_id", ""),
            )
            for post in posts
        ]

    async def _username(self, user_id: str) -> str:
        if not user_id:
            return "unknown"
        cached = self._usernames.get(user_id)
        if cached is not None:
            return cached
        profile = await self.get_user_profile(user_id)
        username = profile.username if profile and profile.username else user_id
        self._usernames[user_id] = username
        return username

    def format_mention(self, username: str, *, user_id: str = "") -> str:
        return f"@{username}"

    # -- Interactive widgets (ChatClient) -----------------------------------

    async def post_actions(
        self,
        ref: ConversationRef,
        text: str,
        actions: list[Action],
        *,
        callback_url: str,
    ) -> str:
        post = await self._driver.posts.create_post(
            channel_id=ref.channel_id,
            message=text,
            root_id=ref.thread_root_id or None,
            props={"attachments": [{"actions": _attachment_actions(actions, callback_url)}]},
        )
        return post["id"]

    async def post_confirmation(
        self, ref: ConversationRef, card: ApprovalCard, actions: list[Action], *, callback_url: str
    ) -> str:
        # Mattermost draws Markdown natively: the card's text form; Allow and
        # Deny (and, on a live card with fields, what is chosen with the
        # button that changes it) as the message's attachments.
        message, attachments = _confirmation_post(card, actions, callback_url)
        post = await self._driver.posts.create_post(
            channel_id=ref.channel_id,
            message=message,
            root_id=ref.thread_root_id or None,
            props={"attachments": attachments},
        )
        return post["id"]

    async def whisper_confirmation(
        self, ref: ConversationRef, user_id: str, card: ApprovalCard, actions: list[Action], *, callback_url: str
    ) -> str:
        # An ephemeral post in the thread, seen by user_id alone. Its buttons
        # work (the click carries what the post said), but the post itself is
        # kept by nobody: each action is marked whispered, so the click's reply
        # says what it decided, and the id comes back marked so a rewrite
        # leaves it as it is.
        # The thread rides along too: a click names no thread, and what the
        # person is told after changing the card's fields lands beside it.
        thread = {THREAD_KEY: ref.thread_root_id} if ref.thread_root_id else {}
        message, attachments = _confirmation_post(
            card, actions, callback_url, marks={WHISPERED_KEY: "1", **thread}
        )
        post: dict[str, Any] = {"channel_id": ref.channel_id, "message": message, "props": {"attachments": attachments}}
        if ref.thread_root_id:
            post["root_id"] = ref.thread_root_id
        created = await self._driver.posts.create_post_ephemeral(user_id=user_id, post=post)
        return f"{_WHISPERED_PREFIX}{created['id']}"

    async def update_confirmation(
        self,
        post_id: str,
        card: ApprovalCard,
        actions: list[Action] | None = None,
        *,
        callback_url: str = "",
    ) -> None:
        if post_id.startswith(_WHISPERED_PREFIX):
            return  # seen by one person, kept by nobody: nothing to rewrite
        message, attachments = _confirmation_post(card, list(actions or ()), callback_url)
        await self._driver.posts.patch_post(
            post_id,
            message=message,
            props={"attachments": attachments},  # type: ignore[arg-type]
        )

    async def post_cards(
        self, ref: ConversationRef, cards: list[Card], *, callback_url: str
    ) -> str:
        # One attachment per card: MM renders each with its own markdown text,
        # coloured edge and row of controls (it keeps as many as we send).
        post = await self._driver.posts.create_post(
            channel_id=ref.channel_id,
            message="",
            root_id=ref.thread_root_id or None,
            props={"attachments": _card_attachments(cards, callback_url)},
        )
        return post["id"]

    async def update_cards(
        self, post_id: str, cards: list[Card], *, callback_url: str
    ) -> None:
        # Same shape, applied to an existing message: a screen redraws itself in
        # place instead of adding a message per click.
        await self._driver.posts.patch_post(
            post_id,
            message="",
            props={  # type: ignore[arg-type]  # the driver mistypes props as str
                "attachments": _card_attachments(cards, callback_url)
            },
        )

    async def delete_post(self, post_id: str) -> None:
        try:
            await self._driver.posts.delete_post(post_id)
        except Exception:
            logger.debug("delete_post failed for %s", post_id, exc_info=True)

    async def retract(self, post_id: str, text: str) -> None:
        # Rewrite the message and drop its attachments, so an expired/cancelled
        # widget's buttons can't be clicked afterwards (MM shows an integration
        # error on a stale click). props is a JSON object here — the driver
        # mistypes patch_post's props as str (create_post types it dict), so the
        # ignore is a library-typing gap, not our bug.
        if post_id.startswith(_WHISPERED_PREFIX):
            return  # seen by one person, kept by nobody: nothing to rewrite
        await self._driver.posts.patch_post(
            post_id,
            message=text,
            props={"attachments": []},  # type: ignore[arg-type]
        )

    async def open_dialog(
        self, trigger_id: str, form: Form, *, submit_url: str, state: str
    ) -> None:
        # trigger_id is short-lived (~3s) — this is called synchronously from the
        # click handler. MM posts the submission to submit_url with state echoed.
        try:
            await self._driver.integration_actions.open_interactive_dialog(
                trigger_id=trigger_id,
                url=submit_url,
                dialog=build_dialog(form, state=state),
            )
        except Exception as exc:
            # Name the field types: the usual cause is a server older than the
            # element needs (multiselect 11.0, date/datetime 11.1).
            raise RuntimeError(
                f"Mattermost refused the dialog (field types: "
                f"{', '.join(sorted({f.type for f in form.fields}))}): {exc}"
            ) from exc

    # -- ChatAdmin port -----------------------------------------------------

    async def create_channel(
        self, name: str, display_name: str, *, private: bool = True, purpose: str = ""
    ) -> str:
        team_id = await self._resolve_team_id()
        channel = await self._driver.channels.create_channel(
            team_id=team_id,
            name=_slugify(name),
            display_name=display_name or name,
            type="P" if private else "O",
            purpose=purpose,
        )
        return channel["id"]

    async def invite_to_channel(self, channel_id: str, user_id: str) -> None:
        await self._driver.channels.add_channel_member(channel_id, user_id=user_id)

    async def get_channel_members(self, channel_id: str) -> list[ChannelMember]:
        members = await self._driver.channels.get_channel_members(channel_id, per_page=200)
        return [
            ChannelMember(
                user_id=m["user_id"], username=await self._username(m["user_id"])
            )
            for m in members
        ]

    async def resolve_username(self, username: str) -> str | None:
        try:
            user = await self._driver.users.get_user_by_username(username.lstrip("@"))
        except Exception:
            return None
        return user.get("id")

    async def open_direct(self, user_id: str) -> str:
        # Mattermost's direct channel is created by naming both members; calling
        # it again on an existing one returns the same channel, so this is safe
        # to do on every approval rather than caching an id that may be stale.
        try:
            channel = await self._driver.channels.create_direct_channel(
                [self._own_user_id, user_id]
            )
        except Exception:
            logger.warning("could not open a direct channel with %s", user_id, exc_info=True)
            return ""
        return channel.get("id", "")

    async def post_message(self, channel_id: str, message: str, *, hop_depth: int = 0) -> str:
        # Top-level post (no root_id), same hop-stamp + chunking as post_reply.
        # Returns the first chunk's id.
        props = {PROPS_KEY: {"depth": hop_depth}} if hop_depth else None
        post_id = ""
        for chunk in chunk_text(replace_charts(message), self._max_post_chars):
            post = await self._driver.posts.create_post(
                channel_id=channel_id, message=chunk, props=props
            )
            post_id = post_id or post["id"]
        return post_id

    async def get_channel_posts(self, channel_id: str, limit: int = 20) -> list[PostSnippet]:
        return await self.get_recent_posts(channel_id, limit)

    async def post_ephemeral(self, channel_id: str, user_id: str, message: str) -> None:
        # Only user_id sees it; markdown is native in MM, so post as-is.
        await self._driver.posts.create_post_ephemeral(
            user_id=user_id, post={"channel_id": channel_id, "message": message}
        )

    async def whisper_notice(
        self, ref: ConversationRef, user_id: str, text: str, *, code: str = "", link: str = "", label: str = "",
    ) -> None:
        # An ephemeral post where the person wrote — in the thread when they
        # did. Mattermost has no button that opens a URL, so the link is a
        # markdown link under the text.
        message = f"{text}\n\n[{label or WHISPER_LINK_LABEL}]({link})" if link else text
        post: dict[str, str] = {"channel_id": ref.channel_id, "message": message}
        if ref.thread_root_id:
            post["root_id"] = ref.thread_root_id
        await self._driver.posts.create_post_ephemeral(user_id=user_id, post=post)

    async def _resolve_team_id(self) -> str:
        if self._team_id:
            return self._team_id
        teams = await self._driver.teams.get_teams_for_user(self._own_user_id)
        if not teams:
            raise RuntimeError("agent belongs to no team; cannot create a channel")
        self._team_id = teams[0]["id"]
        return self._team_id


def _slugify(name: str) -> str:
    """Coerce a channel name to Mattermost's slug rules (lowercase [a-z0-9-])."""
    slug = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")
    return slug or "channel"


def _confirmation_post(
    card: ApprovalCard, actions: list[Action], callback_url: str, *, marks: dict[str, str] | None = None
) -> tuple[str, list[dict[str, Any]]]:
    """A confirmation as a Mattermost post: the card's Markdown and its
    attachments. On a live card with fields, the answers chosen now and the
    button that changes them are an attachment of their own, above the one
    with Allow and Deny — a button lives only at the foot of an attachment.
    ``marks`` go into every button's context; an answered card has none."""
    change = change_inputs_action(card, actions)
    if marks:
        actions = [replace(a, context={**a.context, **marks}) for a in actions]
        change = replace(change, context={**change.context, **marks}) if change else None
    attachments: list[dict[str, Any]] = []
    if change:
        attachments.append(
            {"text": card_answers_markdown(card), "actions": _attachment_actions([change], callback_url)}
        )
    if actions:
        attachments.append({"actions": _attachment_actions(actions, callback_url, offset=1 if change else 0)})
    return card_markdown(card, with_answers=change is None), attachments


def _attachment_actions(
    actions: list[Action], callback_url: str, *, offset: int = 0
) -> list[dict[str, Any]]:
    """Neutral actions -> MM's props.attachments[].actions[]. ``type`` must be
    "button" or "select" (MM silently drops an integration otherwise), each with
    an integration.{url,context} that fires on click: a button carries its value
    in the context statically, a select's pick arrives as ``selected_option``."""
    built: list[dict[str, Any]] = []
    for index, a in enumerate(actions, start=offset):
        action_id = _safe_action_id(a.id, index)
        if a.kind in _MENU_KINDS:
            menu: dict[str, Any] = {
                "id": action_id,
                "name": a.label,
                "type": _MM_MENU,
                "integration": {
                    "url": callback_url,
                    "context": {**a.context, "id": a.id, "label": a.label, **({"data": a.data} if a.data else {})},
                },
            }
            # A picker's choices come from the server (people / channels); a
            # plain select carries its own.
            source = _MM_DATA_SOURCES.get(a.kind)
            if source:
                menu["data_source"] = source
            else:
                menu["options"] = [{"text": c.label, "value": c.value} for c in a.options]
            built.append(menu)
        else:
            built.append(
                {
                    "id": action_id,
                    "name": a.label,
                    "type": _MM_BUTTON,
                    **({"style": a.style} if a.style else {}),
                    "integration": {
                        "url": callback_url,
                        # The click comes back with this context alone: the id and
                        # the label for the message that says what was chosen, the
                        # application's data for the click facts.
                        "context": {
                            **a.context, "value": a.value, "id": a.id, "label": a.label,
                            **({"data": a.data} if a.data else {}),
                        },
                    },
                }
            )
    return built


_STEP_MARK = {STEP_RUNNING: "⏳", STEP_DONE: "✅", STEP_FAILED: "❌"}


def card_text_with_steps(card: Card) -> str:
    """The card's text with its steps as lines under it — what a platform
    without a plan of its own shows of a turn in flight."""
    lines = [card.text] if card.text else []
    for step in card.steps:
        line = f"{_STEP_MARK.get(step.state, '⏳')} {step.title}"
        if step.note:
            line += f" — {step.note}"
        lines.append(line)
    return "\n".join(lines)


def _card_attachments(cards: list[Card], callback_url: str) -> list[dict[str, Any]]:
    """Cards -> MM attachments. The card's text goes INSIDE the attachment, where
    Mattermost renders markdown and draws the coloured edge."""
    built: list[dict[str, Any]] = []
    seen = 0  # action ids must be unique across the MESSAGE, not the card
    for card in cards:
        attachment: dict[str, Any] = {"text": card_text_with_steps(card)}
        if card.accent:
            attachment["color"] = card.accent
        if card.actions:
            attachment["actions"] = _attachment_actions(
                list(card.actions), callback_url, offset=seen
            )
            seen += len(card.actions)
        built.append(attachment)
    return built


def _safe_action_id(action_id: str, index: int) -> str:
    """Mattermost routes a click as /posts/{post}/actions/{action_id} and its
    router only matches ALPHANUMERIC ids — a readable id like "open-greek-drill"
    404s, and the click never reaches the engine. Strip it down and append the
    position, which also keeps ids unique within the message."""
    return f"{''.join(c for c in action_id if c.isalnum())}{index}"
