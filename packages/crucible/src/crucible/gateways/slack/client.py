"""SlackChatClient: the ChatClient + ChatAdmin implementation over Slack's
AsyncWebClient (the bolt app's ``.client``). ChatClient now carries the widget
verbs (post_actions/retract/open_dialog)."""

import logging
import re
from typing import Any

import aiohttp
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from crucible.approvals.card import card_markdown
from crucible.gateways.handle import REPLY_BLOCKS
from crucible.gateways.slack.events import is_direct_channel, ts_time
from crucible.gateways.slack.formatter import markdown_to_mrkdwn
from crucible.gateways.slack.message_text import message_text
from crucible.gateways.slack.rendering import (
    build_action_blocks,
    build_card_blocks,
    build_confirmation_blocks,
    build_modal_view,
)
from crucible.gateways.slack.reply import (
    REPLY_FORMATS,
    REPLY_TEXT,
    reply_posts,
)
from crucible.ports.chat.admin import ChannelMember
from crucible.ports.chat.client import WHISPER_LINK_LABEL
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

# Slack addresses a message by (channel, ts) but the neutral port passes ONE
# id, so the two travel joined by a separator no id of either can contain.
MESSAGE_ID_SEP = "\x1f"
# The id of a card posted to one person alone (whisper_confirmation)
# carries this mark: Slack keeps no such message, so chat.update cannot reach
# it — the verbs that rewrite leave it. Only a click on it offers a way to
# it, a response URL, and the click handler (slack/interactions) spends that
# on the verdict.
_WHISPERED_PREFIX = "whispered:"


def _shared_files(message: dict) -> str:
    """How a file-only message reads in replayed history ("" if it has none)."""
    names = [
        str(f.get("name") or "")
        for f in message.get("files") or []
        if isinstance(f, dict) and f.get("name")
    ]
    return f"[files: {', '.join(names)}]" if names else ""


def chunk_text(text: str, limit: int) -> list[str]:
    """Split into <=limit chunks, preferring paragraph then line boundaries."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks


async def fetch_message(client: AsyncWebClient, channel_id: str, ts: str) -> dict[str, Any] | None:
    """The message ``ts`` of a channel, wherever it stands — at the top or
    inside a thread: conversations.replies narrowed to that ts answers with
    the message itself. Only the message with that very ts counts — an answer
    that is the thread without it is None. Slack's refusal is raised."""
    resp = await client.conversations_replies(
        channel=channel_id, ts=ts, oldest=ts, latest=ts, inclusive=True, limit=1,
    )
    return next(
        (m for m in resp.get("messages") or [] if isinstance(m, dict) and m.get("ts") == ts), None
    )


# The action id of the link button in a whispered notice: Slack reports the click
# of a URL button like any other, and the app acks it and does nothing else.
WHISPER_LINK_ACTION_ID = "whisper_link"


class SlackChatClient:
    def __init__(
        self,
        client: AsyncWebClient,
        *,
        max_post_chars: int = 3500,
        agent_sessions: bool = False,
        reply_format: str = REPLY_BLOCKS,
    ) -> None:
        self._client = client
        self._max_post_chars = max_post_chars
        # How a reply is posted (``REPLY_*``): as blocks — tables and charts
        # drawn by Slack — or as text alone, the way before blocks; the text
        # way is kept for a while for a deployment that wants the old look back.
        if reply_format not in REPLY_FORMATS:
            raise ValueError(f"reply_format must be one of {', '.join(REPLY_FORMATS)}, not {reply_format!r}")
        self._reply_format = reply_format
        # Whether this bot is an agent in Slack's Agents panel (the app has
        # ``agent_view``): then a turn's conversation is marked ``processing``
        # and gets Slack's Stop button. A plain bot has no session to mark.
        self._agent_sessions = agent_sessions
        self._usernames: dict[str, str] = {}  # user_id -> username cache

    async def post_reply(self, ref: ConversationRef, text: str, *, hop_depth: int = 0) -> None:
        # hop_depth is not propagated: Slack messages carry no round-tripping
        # metadata another agent could read (unlike MM post props).
        if self._reply_format == REPLY_TEXT:
            # Agent prose is Markdown; convert BEFORE chunking so a code fence or
            # link never straddles a chunk boundary mid-token.
            await self._post_chunks(ref, markdown_to_mrkdwn(text))
            return
        # Delivering the reply beats formatting it: a reply the blocks cannot
        # be built for, or a post Slack refuses, goes the text way instead.
        try:
            posts = reply_posts(text)
        except Exception:  # noqa: BLE001 - the text way is the fallback for any fault here
            logger.warning("slack: the reply's blocks could not be built; posting as text", exc_info=True)
            await self._post_chunks(ref, markdown_to_mrkdwn(text))
            return
        for post in posts:
            try:
                await self._client.chat_postMessage(
                    channel=ref.channel_id, thread_ts=ref.thread_root_id or None,
                    text=post.text, blocks=list(post.blocks),
                )
            except SlackApiError as exc:
                logger.warning(
                    "slack: refused the reply's blocks (%s); posting that part as text",
                    exc.response.get("error", "?") if exc.response is not None else exc,
                )
                await self._post_chunks(ref, markdown_to_mrkdwn(post.source or post.text))

    async def post_notice(self, ref: ConversationRef, text: str, *, code: str = "") -> None:
        # Port contract: notices are fixed system strings, sent verbatim.
        await self._post_chunks(ref, text)

    async def post_files(
        self, ref: ConversationRef, files: list[OutgoingFile], *, text: str = "", hop_depth: int = 0
    ) -> None:
        # files_upload_v2 runs Slack's three-step external upload and posts one
        # message carrying every file, with the caption as its comment.
        await self._client.files_upload_v2(
            file_uploads=[
                {"filename": file.name, "content": file.data, "title": file.name}
                for file in files
            ],
            channel=ref.channel_id,
            thread_ts=ref.thread_root_id or None,
            initial_comment=markdown_to_mrkdwn(text) if text else None,
        )

    async def _post_chunks(self, ref: ConversationRef, text: str) -> None:
        for chunk in chunk_text(text, self._max_post_chars):
            await self._client.chat_postMessage(
                channel=ref.channel_id, thread_ts=ref.thread_root_id or None, text=chunk
            )

    async def set_busy(self, ref: ConversationRef, busy: bool) -> None:
        """The agent session's status (``ConversationView``): ``processing``
        while the turn runs — Slack shows a working indicator and its Stop
        button, which comes back as ``agent_session_stopped`` — and ``active``
        after. A session is a thread (``channel_id`` + ``thread_ts``): the
        thread the turn answers in, or, for a turn answered at the top of a
        direct message, the thread Slack opens under the person's message when
        its status is set. Nothing without ``agent_sessions``: a plain bot has
        no session, and an app without the feature gets an error here, which
        is logged and nothing else."""
        await self._set_session_status(ref, "processing" if busy else "active")

    async def set_waiting(self, ref: ConversationRef, waiting: bool) -> None:
        """``suspended`` while a call waits on the person's answer — Slack's
        own status for "cannot go on until the user intervenes" — and
        ``processing`` again after. The same session as ``set_busy``, the same
        silence without ``agent_sessions``."""
        await self._set_session_status(ref, "suspended" if waiting else "processing")

    async def _set_session_status(self, ref: ConversationRef, status: str) -> None:
        """The agent session's status: the session is a thread — the thread
        the turn answers in, or, for a turn answered at the top of a direct
        message, the one Slack opens under the person's message. Nothing
        without ``agent_sessions``; an app without the feature gets an error
        here, which is logged and nothing else."""
        # A session is a person's direct message with the bot: in a channel's
        # thread the status, and the Stop button, would be everyone's who
        # reads it — the session is not set there.
        thread = ref.thread_root_id or ref.message_id
        if not self._agent_sessions or not thread or not is_direct_channel(ref.channel_id):
            return
        try:
            await self._client.api_call(
                api_method="agents.sessions.setStatus",
                json={"channel_id": ref.channel_id, "thread_ts": thread, "status": status},
            )
        except SlackApiError as exc:
            logger.debug("agent session status not set for %s: %s", thread, _err(exc))
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            # A network that did not answer is no reason the turn should not run.
            logger.debug("agent session status not set for %s: %s", thread, exc)

    async def add_reaction(self, ref: ConversationRef, name: str) -> None:
        try:
            await self._client.reactions_add(
                channel=ref.channel_id, timestamp=ref.message_id, name=name
            )
        except SlackApiError as exc:
            if _err(exc) != "already_reacted":
                logger.debug("reactions_add %r failed: %s", name, _err(exc))

    async def remove_reaction(self, ref: ConversationRef, name: str) -> None:
        try:
            await self._client.reactions_remove(
                channel=ref.channel_id, timestamp=ref.message_id, name=name
            )
        except SlackApiError as exc:
            if _err(exc) != "no_reaction":
                logger.debug("reactions_remove %r failed: %s", name, _err(exc))

    async def get_user_profile(self, user_id: str) -> UserProfile | None:
        try:
            resp = await self._client.users_info(user=user_id)
        except SlackApiError:
            logger.warning("users_info %s failed", user_id, exc_info=True)
            return None
        user = resp.get("user") or {}
        profile = user.get("profile") or {}
        return UserProfile(
            username=user.get("name", ""),
            display_name=profile.get("display_name") or profile.get("real_name") or user.get("name", ""),
            is_bot=bool(user.get("is_bot")),
            email=profile.get("email") or "",
        )

    async def resolve_channel(self, channel_id: str) -> str:
        try:
            resp = await self._client.conversations_info(channel=channel_id)
        except SlackApiError:
            logger.warning("conversations_info %s failed", channel_id, exc_info=True)
            return ""
        return (resp.get("channel") or {}).get("name", "")

    async def get_thread_posts(self, ref: ConversationRef) -> list[PostSnippet]:
        root = ref.thread_root_id or ref.conversation_id
        try:
            resp = await self._client.conversations_replies(channel=ref.channel_id, ts=root)
        except SlackApiError:
            logger.warning("conversations_replies %s failed", root, exc_info=True)
            return []
        return await self._to_snippets(resp.get("messages") or [])

    async def get_recent_posts(self, channel_id: str, limit: int = 20) -> list[PostSnippet]:
        try:
            resp = await self._client.conversations_history(channel=channel_id, limit=limit)
        except SlackApiError:
            logger.warning("conversations_history %s failed", channel_id, exc_info=True)
            return []
        # history is newest-first; snippets are chronological.
        return await self._to_snippets(list(reversed(resp.get("messages") or [])))

    async def get_post(self, ref: ConversationRef, message_id: str) -> PostSnippet | None:
        if not message_id:
            return None
        try:
            message = await fetch_message(self._client, ref.channel_id, message_id)
        except SlackApiError as exc:
            if _err(exc) in _NO_SUCH_MESSAGE:
                return None
            raise
        if message is None:
            return None
        root = ref.thread_root_id
        # A thread's conversation holds the thread: its root and its replies.
        if root and message_id != root and message.get("thread_ts") != root:
            return None
        snippets = await self._to_snippets([message])
        return snippets[0] if snippets else None

    def format_mention(self, username: str, *, user_id: str = "") -> str:
        # A Slack mention is the user id in angle brackets; a bare @name is
        # text, and the gateway on the other side would not see a mention.
        return f"<@{user_id}>" if user_id else f"@{username}"

    # -- Interactive widgets (ChatClient) -----------------------------------

    async def post_actions(
        self,
        ref: ConversationRef,
        text: str,
        actions: list[Action],
        *,
        callback_url: str,
    ) -> str:
        # callback_url is unused: Socket Mode delivers clicks over the WebSocket,
        # routed by action_id, not to a URL.
        # The prompt text is model-authored (ask_user_* tools) — convert it; the
        # section block renders mrkdwn.
        text = markdown_to_mrkdwn(text)
        resp = await self._client.chat_postMessage(
            channel=ref.channel_id,
            thread_ts=ref.thread_root_id or None,
            text=text,
            blocks=build_action_blocks(text, actions),
        )
        return f"{resp.get('channel', ref.channel_id)}{MESSAGE_ID_SEP}{resp.get('ts', '')}"

    async def post_confirmation(
        self, ref: ConversationRef, card: ApprovalCard, actions: list[Action], *, callback_url: str
    ) -> str:
        # Native Block Kit: the headline as a section, the facts as its fields,
        # the verbatim block as a code section, the answers as buttons. The
        # text form travels as the notification fallback.
        resp = await self._client.chat_postMessage(
            channel=ref.channel_id,
            thread_ts=ref.thread_root_id or None,
            text=markdown_to_mrkdwn(card_markdown(card)),
            blocks=build_confirmation_blocks(card, actions),
        )
        return f"{resp.get('channel', ref.channel_id)}{MESSAGE_ID_SEP}{resp.get('ts', '')}"

    async def whisper_confirmation(
        self, ref: ConversationRef, user_id: str, card: ApprovalCard, actions: list[Action], *, callback_url: str
    ) -> str:
        # An ephemeral message in the thread, seen by user_id alone, drawn as
        # a card is. Slack keeps no such message: nothing here can rewrite it
        # afterwards; a click on it is answered by the click handler.
        resp = await self._client.chat_postEphemeral(
            channel=ref.channel_id,
            user=user_id,
            thread_ts=await self._whisper_thread(ref),
            text=markdown_to_mrkdwn(card_markdown(card)),
            blocks=build_confirmation_blocks(card, actions),
        )
        return f"{_WHISPERED_PREFIX}{ref.channel_id}{MESSAGE_ID_SEP}{resp.get('message_ts', '')}"

    async def update_confirmation(
        self,
        post_id: str,
        card: ApprovalCard,
        actions: list[Action] | None = None,
        *,
        callback_url: str = "",
    ) -> None:
        await self._rewrite(
            post_id,
            markdown_to_mrkdwn(card_markdown(card)),
            build_confirmation_blocks(card, list(actions or [])),
        )

    async def delete_post(self, post_id: str) -> None:
        channel, _, ts = post_id.partition(MESSAGE_ID_SEP)
        if not ts:
            return
        try:
            await self._client.chat_delete(channel=channel, ts=ts)
        except SlackApiError:
            logger.debug("chat_delete failed for %s", post_id, exc_info=True)

    async def retract(self, post_id: str, text: str) -> None:
        # Converted HERE rather than inside _rewrite: the other caller passes
        # text that has already been through the formatter, and running it twice
        # would send `*bold*` back through the italic rule as `_bold_`.
        await self._rewrite(post_id, markdown_to_mrkdwn(text), [])

    async def post_cards(
        self, ref: ConversationRef, cards: list[Card], *, callback_url: str
    ) -> str:
        # callback_url is unused: Socket Mode delivers clicks over the WebSocket.
        resp = await self._client.chat_postMessage(
            channel=ref.channel_id,
            thread_ts=ref.thread_root_id or None,
            text=_fallback_text(cards),
            blocks=build_card_blocks(cards),
        )
        return f"{resp.get('channel', ref.channel_id)}{MESSAGE_ID_SEP}{resp.get('ts', '')}"

    async def update_cards(
        self, post_id: str, cards: list[Card], *, callback_url: str
    ) -> None:
        # A click's context rides inside the blocks, so a redraw is the same
        # blocks rebuilt from the new state.
        await self._rewrite(post_id, _fallback_text(cards), build_card_blocks(cards))

    async def _rewrite(self, post_id: str, text: str, blocks: list) -> None:
        if post_id.startswith(_WHISPERED_PREFIX):
            return  # seen by one person, kept by nobody: nothing to rewrite
        channel, _, ts = post_id.partition(MESSAGE_ID_SEP)
        if not ts:
            return
        try:
            await self._client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks)
        except SlackApiError:
            logger.debug("chat_update failed for %s", post_id, exc_info=True)

    async def open_dialog(
        self, trigger_id: str, form: Form, *, submit_url: str, state: str
    ) -> None:
        # submit_url is unused: a Slack modal submission arrives as a view_submission
        # over the socket, not as an HTTP POST.
        await self._client.views_open(trigger_id=trigger_id, view=build_modal_view(form, state))

    # -- ChatAdmin port -----------------------------------------------------

    async def create_channel(
        self, name: str, display_name: str, *, private: bool = True, purpose: str = ""
    ) -> str:
        resp = await self._client.conversations_create(name=_slug(name), is_private=private)
        channel_id = (resp.get("channel") or {}).get("id", "")
        if purpose and channel_id:
            try:
                await self._client.conversations_setPurpose(channel=channel_id, purpose=purpose)
            except SlackApiError:
                logger.debug("conversations_setPurpose failed for %s", channel_id, exc_info=True)
        return channel_id

    async def invite_to_channel(self, channel_id: str, user_id: str) -> None:
        await self._client.conversations_invite(channel=channel_id, users=user_id)

    async def get_channel_members(self, channel_id: str) -> list[ChannelMember]:
        try:
            resp = await self._client.conversations_members(channel=channel_id)
        except SlackApiError:
            logger.warning("conversations_members %s failed", channel_id, exc_info=True)
            return []
        return [
            ChannelMember(user_id=uid, username=await self._username(uid))
            for uid in (resp.get("members") or [])
        ]

    async def resolve_username(self, username: str) -> str | None:
        # Slack has no @username lookup; scan the workspace by handle (bounded).
        # Agents are resolved by name via the directory first, so this is only hit
        # for a stray @username.
        target = username.lstrip("@").lower()
        try:
            resp = await self._client.users_list(limit=200)
        except SlackApiError:
            return None
        for user in resp.get("members") or []:
            if str(user.get("name", "")).lower() == target:
                return user.get("id")
        return None

    async def open_direct(self, user_id: str) -> str:
        # conversations.open is idempotent: an existing IM comes back rather than
        # a second one being created.
        try:
            resp = await self._client.conversations_open(users=user_id)
        except SlackApiError:
            logger.warning("could not open a direct conversation with %s", user_id)
            return ""
        return str((resp.get("channel") or {}).get("id") or "")

    async def post_message(self, channel_id: str, message: str, *, hop_depth: int = 0) -> str:
        # hop_depth is not carried on Slack (no message metadata); loop protection
        # falls back to the rate window. The message is model-authored Markdown
        # (send_message tool) — convert like a reply.
        resp = await self._client.chat_postMessage(
            channel=channel_id, text=markdown_to_mrkdwn(message)
        )
        return resp.get("ts", "")

    async def get_channel_posts(self, channel_id: str, limit: int = 20) -> list[PostSnippet]:
        return await self.get_recent_posts(channel_id, limit)

    async def post_ephemeral(self, channel_id: str, user_id: str, message: str) -> None:
        # Visible only to user_id; convert Markdown to mrkdwn like a normal reply.
        await self._client.chat_postEphemeral(
            channel=channel_id, user=user_id, text=markdown_to_mrkdwn(message)
        )

    async def whisper_notice(
        self, ref: ConversationRef, user_id: str, text: str, *, code: str = "", link: str = "", label: str = "",
    ) -> None:
        # An ephemeral post where the person wrote — in the thread when they
        # did — with the link as a button: Slack posts a button's URL to the
        # person's browser and tells the app of the click, which is acked and
        # nothing more (WHISPER_LINK_ACTION_ID).
        mrkdwn = markdown_to_mrkdwn(text)
        blocks: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": mrkdwn}}]
        if link:
            blocks.append({"type": "actions", "elements": [{
                "type": "button", "action_id": WHISPER_LINK_ACTION_ID, "url": link,
                "text": {"type": "plain_text", "text": label or WHISPER_LINK_LABEL},
            }]})
        await self._client.chat_postEphemeral(
            channel=ref.channel_id, user=user_id, text=mrkdwn, blocks=blocks,
            thread_ts=await self._whisper_thread(ref),
        )

    # -- internals ----------------------------------------------------------

    async def _whisper_thread(self, ref: ConversationRef) -> str | None:
        """Where a whisper goes: the thread the conversation is in, when
        Slack would show it there — an ephemeral message in a thread is shown
        only once the thread has a reply; under a message nobody has answered
        yet it is invisible until the thread is opened by hand, and the message
        wears no sign of it. Such a whisper goes beside the message, at the
        top of the channel. A thread the API would not tell about is taken
        as active, as before."""
        root = ref.thread_root_id
        if not root:
            return None
        try:
            resp = await self._client.conversations_replies(channel=ref.channel_id, ts=root, limit=2)
        except SlackApiError:
            logger.debug("conversations_replies %s failed; whispering into the thread", root, exc_info=True)
            return root
        return root if len(resp.get("messages") or []) > 1 else None

    async def _to_snippets(self, messages: list[dict]) -> list[PostSnippet]:
        """Replayed history: what each message says (``message_text`` — a
        bot's blocks and attachments too). A message with files but no text is
        still something someone sent, so it is described by its files rather
        than dropped."""
        snippets = []
        for m in messages:
            if not isinstance(m, dict) or m.get("subtype") in ("channel_join", "channel_leave"):
                continue
            text = message_text(m) or _shared_files(m)
            if not text:
                continue
            user_id = m.get("user") or m.get("bot_id") or ""
            snippets.append(
                PostSnippet(
                    message_id=m.get("ts", ""),
                    username=await self._username(user_id),
                    text=text,
                    timestamp=ts_time(m.get("ts", "")),
                    user_id=user_id,
                )
            )
        return snippets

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


# What Slack answers for a ts that names no message in the channel.
_NO_SUCH_MESSAGE = frozenset({"thread_not_found", "message_not_found", "invalid_ts_latest", "invalid_ts_oldest"})


def _err(exc: SlackApiError) -> str:
    return exc.response.get("error", "unknown") if exc.response else "unknown"


def _slug(name: str) -> str:
    """Coerce a channel name to Slack's rules (lowercase, [a-z0-9-_], <= 80)."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")
    return (slug or "channel")[:80]


def _fallback_text(cards: list[Card]) -> str:
    """The notification line for clients that don't render blocks."""
    line = next((c.text.splitlines()[0] for c in cards if c.text.strip()), " ")
    return markdown_to_mrkdwn(line)
