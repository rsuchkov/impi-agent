# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""SlackChatClient over a fake AsyncWebClient (offline; no network)."""

import pytest
from slack_sdk.errors import SlackApiError

from crucible.gateways.slack.client import WHISPER_LINK_ACTION_ID, SlackChatClient
from crucible.ports.chat.types import (
    Action,
    ConversationRef,
    Form,
    FormField,
    OutgoingFile,
)
from crucible.testing.slack import FakeWeb


def _sc(web) -> SlackChatClient:
    return SlackChatClient(web)  # type: ignore[arg-type]  # FakeWeb duck-types AsyncWebClient


def _ref(channel="C1", conv="100.1", msg="100.1", root="100.1") -> ConversationRef:
    return ConversationRef(channel_id=channel, conversation_id=conv, message_id=msg, thread_root_id=root)


async def test_post_reply_into_thread() -> None:
    web = FakeWeb()
    await _sc(web).post_reply(_ref(root="100.1"), "hello")
    kw = web.last("chat_postMessage")
    assert kw["channel"] == "C1" and kw["thread_ts"] == "100.1" and kw["text"] == "hello"
    assert kw["blocks"] == [{"type": "section", "text": {"type": "mrkdwn", "text": "hello"}}]


async def test_post_reply_top_level_has_no_thread_ts() -> None:
    web = FakeWeb()
    await _sc(web).post_reply(_ref(root=""), "hi")  # DM/channel session
    assert web.last("chat_postMessage")["thread_ts"] is None


async def test_add_reaction_targets_the_message_and_swallows_dupes() -> None:
    web = FakeWeb()
    web.raise_on["reactions_add"] = SlackApiError("x", {"error": "already_reacted"})
    await _sc(web).add_reaction(_ref(msg="105.2"), "eyes")  # must not raise
    kw = web.last("reactions_add")
    assert kw["timestamp"] == "105.2" and kw["name"] == "eyes"


async def test_post_actions_returns_channel_and_ts_and_retract_updates() -> None:
    web = FakeWeb(chat_postMessage={"channel": "C1", "ts": "200.5"})
    client = _sc(web)
    action = Action(id="o0", label="Yes", value="Yes", context={"token": "T"})
    post_id = await client.post_actions(_ref(), "Choose", [action], callback_url="unused")
    assert post_id == "C1\x1f200.5"
    kw = web.last("chat_postMessage")
    assert kw["blocks"][0]["type"] == "section"

    await client.retract(post_id, "expired")
    up = web.last("chat_update")
    assert up["channel"] == "C1" and up["ts"] == "200.5" and up["blocks"] == []


async def test_open_dialog_opens_a_view_with_the_form_token() -> None:
    web = FakeWeb()
    form = Form(title="Bug", fields=(FormField(name="s", label="Summary"),))
    await _sc(web).open_dialog("TRIG", form, submit_url="unused", state="FTOK")
    kw = web.last("views_open")
    assert kw["trigger_id"] == "TRIG"
    assert kw["view"]["private_metadata"] == "FTOK"


async def test_get_recent_posts_is_chronological() -> None:
    web = FakeWeb(
        conversations_history={
            "messages": [  # Slack returns newest-first
                {"ts": "3", "user": "U", "text": "third"},
                {"ts": "2", "user": "U", "text": "second"},
                {"ts": "1", "user": "U", "text": "first"},
            ]
        },
        users_info={"user": {"name": "roman", "profile": {}}},
    )
    posts = await _sc(web).get_recent_posts("C1", limit=10)
    assert [p.text for p in posts] == ["first", "second", "third"]
    assert posts[0].username == "roman"


async def test_get_thread_posts_uses_channel_and_root() -> None:
    web = FakeWeb(
        conversations_replies={"messages": [{"ts": "1", "user": "U", "text": "root"}]},
        users_info={"user": {"name": "u", "profile": {}}},
    )
    await _sc(web).get_thread_posts(_ref(channel="C9", root="50.1"))
    kw = web.last("conversations_replies")
    assert kw["channel"] == "C9" and kw["ts"] == "50.1"


_ONYX = {
    "ts": "200.2", "thread_ts": "100.1", "bot_id": "BONYX", "subtype": "bot_message",
    "text": "Hello! Onyx has some results for you!",
    "blocks": [
        {"type": "section", "text": {"type": "mrkdwn", "text": "The certificate is renewed in the *admin console*."}},
        {"type": "header", "text": {"type": "plain_text", "text": "Reference Documents"}},
        {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "👍"}}]},
    ],
}


async def test_history_reads_a_bots_blocks_not_only_its_notification_line() -> None:
    web = FakeWeb(
        conversations_replies={"messages": [{"ts": "100.1", "user": "U", "text": "how do I renew the cert?"}, _ONYX]},
        users_info={"user": {"name": "onyx", "profile": {}}},
    )
    posts = await _sc(web).get_thread_posts(_ref())
    assert posts[1].text == (
        "Hello! Onyx has some results for you!\n"
        "The certificate is renewed in the *admin console*.\n"
        "Reference Documents"
    )


async def test_a_message_of_files_alone_is_still_its_files() -> None:
    web = FakeWeb(
        conversations_history={"messages": [{"ts": "1", "user": "U", "text": "", "files": [{"name": "a.png"}]}]},
        users_info={"user": {"name": "u", "profile": {}}},
    )
    assert [p.text for p in await _sc(web).get_recent_posts("C1")] == ["[files: a.png]"]


async def test_get_post_reads_one_message_of_the_thread_whole() -> None:
    web = FakeWeb(conversations_replies={"messages": [_ONYX]}, users_info={"user": {"name": "onyx", "profile": {}}})
    post = await _sc(web).get_post(_ref(channel="C1", root="100.1"), "200.2")
    assert post is not None and post.message_id == "200.2" and post.username == "onyx"
    assert "admin console" in post.text
    # Narrowed to that very ts, in the conversation's channel.
    kw = web.last("conversations_replies")
    assert kw == {"channel": "C1", "ts": "200.2", "oldest": "200.2", "latest": "200.2", "inclusive": True, "limit": 1}


async def test_get_post_finds_the_root_of_the_thread_and_nothing_of_another() -> None:
    root = {"ts": "100.1", "thread_ts": "100.1", "user": "U", "text": "the question"}
    elsewhere = {**_ONYX, "thread_ts": "900.9"}
    top_level = {"ts": "300.3", "user": "U", "text": "unthreaded"}
    for message, found in ((root, True), (elsewhere, False), (top_level, False)):
        web = FakeWeb(conversations_replies={"messages": [message]}, users_info={"user": {"name": "u", "profile": {}}})
        post = await _sc(web).get_post(_ref(root="100.1"), message["ts"])
        assert (post is not None) is found, message
    # A conversation that is the channel holds any message of it.
    web = FakeWeb(conversations_replies={"messages": [elsewhere]}, users_info={"user": {"name": "u", "profile": {}}})
    assert await _sc(web).get_post(_ref(conv="C1", root=""), "200.2") is not None


async def test_get_post_takes_only_the_message_with_that_ts() -> None:
    # A thread answered without the asked ts is no answer.
    web = FakeWeb(conversations_replies={"messages": [{"ts": "100.1", "user": "U", "text": "root"}]})
    assert await _sc(web).get_post(_ref(), "200.2") is None
    assert await _sc(web).get_post(_ref(conv="C1", root=""), "200.2") is None
    assert await _sc(web).get_post(_ref(), "") is None


async def test_get_post_of_no_such_ts_is_none_and_other_errors_are_raised() -> None:
    web = FakeWeb()
    web.raise_on["conversations_replies"] = SlackApiError("x", {"error": "thread_not_found"})
    assert await _sc(web).get_post(_ref(), "1.2") is None
    web.raise_on["conversations_replies"] = SlackApiError("x", {"error": "ratelimited"})
    with pytest.raises(SlackApiError):
        await _sc(web).get_post(_ref(), "1.2")


# --- ChatAdmin port ---------------------------------------------------------


async def test_create_channel_slugifies_and_sets_purpose() -> None:
    web = FakeWeb(conversations_create={"channel": {"id": "C9"}})
    cid = await _sc(web).create_channel("War Room!", "War Room", private=True, purpose="the plan")
    assert cid == "C9"
    create = web.last("conversations_create")
    assert create["name"] == "war-room" and create["is_private"] is True  # slugified
    assert web.last("conversations_setPurpose")["purpose"] == "the plan"


async def test_invite_and_get_members() -> None:
    web = FakeWeb(
        conversations_members={"members": ["U1", "U2"]},
        users_info={"user": {"name": "roman", "profile": {}}},
    )
    client = _sc(web)
    await client.invite_to_channel("C1", "U9")
    assert web.last("conversations_invite") == {"channel": "C1", "users": "U9"}
    members = await client.get_channel_members("C1")
    assert [m.user_id for m in members] == ["U1", "U2"]


async def test_post_message_returns_ts() -> None:
    web = FakeWeb(chat_postMessage={"ts": "3.3"})
    assert await _sc(web).post_message("C1", "hello") == "3.3"
    assert web.last("chat_postMessage") == {"channel": "C1", "text": "hello"}


async def test_resolve_username_scans_the_workspace() -> None:
    web = FakeWeb(users_list={"members": [{"name": "roman", "id": "U1"}, {"name": "dev", "id": "U2"}]})
    assert await _sc(web).resolve_username("@dev") == "U2"
    assert await _sc(web).resolve_username("nobody") is None


# --- outgoing formatting (markdown -> mrkdwn at the adapter boundary) ---------


async def test_post_reply_converts_markdown_to_mrkdwn() -> None:
    web = FakeWeb()
    await _sc(web).post_reply(_ref(), "# Report\n**done**, see [docs](https://x.com)")
    kw = web.last("chat_postMessage")
    assert kw["text"] == "*Report*\n*done*, see <https://x.com|docs>"
    assert kw["blocks"][0]["text"]["text"] == "*Report*\n*done*, see <https://x.com|docs>"


async def test_a_table_in_a_reply_is_a_table_block() -> None:
    web = FakeWeb()
    await _sc(web).post_reply(_ref(), "| A | B |\n|---|---|\n| 1 | 2 |")
    kw = web.last("chat_postMessage")
    assert [b["type"] for b in kw["blocks"]] == ["table"]
    assert kw["text"] == "| A | B |\n| --- | --- |\n| 1 | 2 |"


async def test_post_notice_is_verbatim() -> None:
    # Port contract: notices are fixed system strings, never reformatted.
    web = FakeWeb()
    await _sc(web).post_notice(_ref(), "**not** rendered [x](y)")
    assert web.last("chat_postMessage")["text"] == "**not** rendered [x](y)"


async def test_post_actions_section_text_is_converted() -> None:
    web = FakeWeb(chat_postMessage={"channel": "C1", "ts": "1.2"})
    await _sc(web).post_actions(
        _ref(), "Deploy **prod**?", [Action(id="a1", label="Go")], callback_url="unused"
    )
    kw = web.last("chat_postMessage")
    assert kw["text"] == "Deploy *prod*?"
    section = kw["blocks"][0]
    assert section["text"]["text"] == "Deploy *prod*?"


async def test_post_message_converts_markdown() -> None:
    web = FakeWeb(chat_postMessage={"ts": "3.4"})
    await _sc(web).post_message("C9", "**ping** [here](https://a.b)")
    assert web.last("chat_postMessage")["text"] == "*ping* <https://a.b|here>"


async def test_long_reply_formats_before_chunking_fence_not_split(monkeypatch) -> None:
    # The text way a reply takes when its blocks cannot be built: a fence
    # longer than the chunk limit, so conversion must happen before the
    # splitter, and chunk boundaries must not fall mid-token (paragraph cuts).
    import crucible.gateways.slack.client as client_module

    def broken(markdown: str):
        raise RuntimeError("boom")

    monkeypatch.setattr(client_module, "reply_posts", broken)
    web = FakeWeb()
    client = SlackChatClient(web, max_post_chars=200)  # type: ignore[arg-type]
    code = "\n".join(f"line_{i} = '**not bold**'" for i in range(20))
    text = f"**intro**\n\n```python\n{code}\n```\n\ntail **bold**"
    await client.post_reply(_ref(), text)
    chunks = [kw["text"] for n, kw in web.calls if n == "chat_postMessage"]
    joined = "\n\n".join(chunks)
    assert len(chunks) > 1 and all("blocks" not in kw for n, kw in web.calls if n == "chat_postMessage")
    assert "**not bold**" in joined          # fence content untouched
    assert "*intro*" in joined and "tail *bold*" in joined
    assert all(len(c) <= 200 for c in chunks)


async def test_post_ephemeral_converts_markdown_and_targets_user() -> None:
    web = FakeWeb()
    await _sc(web).post_ephemeral("C1", "U9", "**secret** [x](https://a.b)")
    kw = web.last("chat_postEphemeral")
    assert kw["channel"] == "C1" and kw["user"] == "U9"
    assert kw["text"] == "*secret* <https://a.b|x>"


async def test_snippets_carry_the_author_user_id() -> None:
    web = FakeWeb(conversations_replies={"messages": [
        {"ts": "100.1", "user": "U-author", "text": "hello"},
    ]})
    snippets = await _sc(web).get_thread_posts(_ref())
    assert [(s.message_id, s.user_id) for s in snippets] == [("100.1", "U-author")]


async def test_a_message_with_only_files_is_replayed_as_its_files() -> None:
    # A shared photo has no text; dropping it would erase it from history.
    web = FakeWeb(
        conversations_replies={
            "messages": [
                {"ts": "1.0", "user": "U1", "text": "",
                 "files": [{"id": "F1", "name": "screen.png"}]},
            ]
        },
        users_info={"user": {"name": "roman"}},
    )

    snippets = await _sc(web).get_thread_posts(_ref())

    assert [s.text for s in snippets] == ["[files: screen.png]"]


async def test_post_files_uploads_into_the_thread_with_the_caption() -> None:
    web = FakeWeb()

    await _sc(web).post_files(
        _ref(root="100.1"),
        [OutgoingFile(name="chart.png", data=b"PNG", mime="image/png")],
        text="**the trend**",
    )

    kw = web.last("files_upload_v2")
    assert kw["channel"] == "C1" and kw["thread_ts"] == "100.1"
    assert kw["file_uploads"] == [
        {"filename": "chart.png", "content": b"PNG", "title": "chart.png"}
    ]
    assert kw["initial_comment"] == "*the trend*"  # Markdown -> mrkdwn, like a reply


async def test_post_files_without_a_caption_sends_none() -> None:
    web = FakeWeb()

    await _sc(web).post_files(_ref(root=""), [OutgoingFile(name="a.txt", data=b"x")])

    kw = web.last("files_upload_v2")
    assert kw["initial_comment"] is None and kw["thread_ts"] is None


async def test_a_users_email_is_read_when_the_app_may_see_it() -> None:
    # Only with the users:read.email scope does Slack put it in the profile.
    seen = FakeWeb(users_info={"user": {"name": "roman", "profile": {"email": "roman@example.com"}}})
    hidden = FakeWeb(users_info={"user": {"name": "roman", "profile": {}}})
    profile = await _sc(seen).get_user_profile("U1")
    assert profile is not None and profile.email == "roman@example.com"
    profile = await _sc(hidden).get_user_profile("U1")
    assert profile is not None and profile.email == ""


async def test_busy_marks_the_agent_session_and_a_top_level_message_is_left_alone() -> None:
    """``set_busy`` is Slack's agent session status: processing while the turn
    runs (the panel shows its indicator and Stop), active after. A session is a
    thread; a top-level message has none. An app without the feature gets an
    error, which costs the turn nothing."""
    web = FakeWeb()
    agent = SlackChatClient(web, agent_sessions=True)  # type: ignore[arg-type]
    await agent.set_busy(_ref(channel="D1", root="100.1"), True)
    await agent.set_busy(_ref(channel="D1", root="100.1"), False)
    assert [kw for _, kw in web.calls] == [
        {"api_method": "agents.sessions.setStatus", "json": {"channel_id": "D1", "thread_ts": "100.1", "status": "processing"}},
        {"api_method": "agents.sessions.setStatus", "json": {"channel_id": "D1", "thread_ts": "100.1", "status": "active"}},
    ]
    # A turn answered at the top of a direct message: the session Slack opens under the person's message.
    await agent.set_busy(_ref(channel="D1", msg="105.2", root=""), True)
    assert web.last("api_call")["json"]["thread_ts"] == "105.2"
    # A plain bot (no agent_view) has no session to mark, whatever the thread.
    await _sc(web).set_busy(_ref(root="100.1"), True)
    assert len(web.calls) == 3
    web.raise_on["api_call"] = SlackApiError("x", {"error": "not_allowed_token_type"})
    await agent.set_busy(_ref(root="100.1"), True)  # must not raise
    import aiohttp

    web.raise_on["api_call"] = aiohttp.ClientConnectionError("no route")  # type: ignore[assignment]
    await agent.set_busy(_ref(root="100.1"), True)  # a network that did not answer: nor this


async def test_delete_post_removes_the_message_and_a_refusal_costs_nothing() -> None:
    web = FakeWeb()
    client = _sc(web)
    await client.delete_post("C1\x1f100.5")
    assert web.last("chat_delete") == {"channel": "C1", "ts": "100.5"}
    web.raise_on["chat_delete"] = SlackApiError("x", {"error": "message_not_found"})
    await client.delete_post("C1\x1f100.5")  # must not raise
    await client.delete_post("no-separator")  # nothing to delete
    assert len(web.all("chat_delete")) == 2


async def test_waiting_suspends_the_agent_session_and_processing_resumes_it() -> None:
    web = FakeWeb()
    agent = SlackChatClient(web, agent_sessions=True)  # type: ignore[arg-type]
    await agent.set_waiting(_ref(channel="D1", root="100.1"), True)
    await agent.set_waiting(_ref(channel="D1", root="100.1"), False)
    assert [kw["json"]["status"] for _, kw in web.calls] == ["suspended", "processing"]
    await _sc(web).set_waiting(_ref(root="100.1"), True)  # a plain bot: no session
    assert len(web.calls) == 2
    web.raise_on["api_call"] = SlackApiError("x", {"error": "not_allowed_token_type"})
    await agent.set_waiting(_ref(root="100.1"), True)  # must not raise


async def test_a_private_notice_is_an_ephemeral_post_with_the_link_as_a_button() -> None:
    web = FakeWeb(conversations_replies={"messages": [{"ts": "100.1"}, {"ts": "100.2"}]})  # an active thread
    await _sc(web).whisper_notice(
        _ref(channel="C1", root="100.1"), "U9", "Sign in to **Okta** to go on.",
        code="not_admitted", link="https://idp.example/s?x=1", label="Sign in",
    )
    kw = web.last("chat_postEphemeral")
    assert (kw["channel"], kw["user"], kw["thread_ts"]) == ("C1", "U9", "100.1")  # where they wrote, in the thread
    assert kw["text"] == "Sign in to *Okta* to go on."
    assert kw["blocks"][0] == {"type": "section", "text": {"type": "mrkdwn", "text": "Sign in to *Okta* to go on."}}
    (button,) = kw["blocks"][1]["elements"]
    assert (button["type"], button["url"], button["text"]["text"], button["action_id"]) == (
        "button", "https://idp.example/s?x=1", "Sign in", WHISPER_LINK_ACTION_ID,
    )
    # Without a link there is no button; outside a thread no thread_ts; no label = the default word.
    await _sc(web).whisper_notice(_ref(root=""), "U9", "Not now.")
    kw = web.last("chat_postEphemeral")
    assert len(kw["blocks"]) == 1 and kw["thread_ts"] is None
    await _sc(web).whisper_notice(_ref(root=""), "U9", "Go.", link="https://x.example")
    assert web.last("chat_postEphemeral")["blocks"][1]["elements"][0]["text"]["text"] == "Open"


def test_a_mention_is_by_id_where_one_is_known_and_by_name_where_not() -> None:
    client = _sc(FakeWeb())
    assert client.format_mention("corp-coder", user_id="U123") == "<@U123>"
    assert client.format_mention("corp-coder") == "@corp-coder"


async def test_a_whisper_goes_beside_the_message_until_its_thread_has_a_reply() -> None:
    """Slack shows an ephemeral message in a thread only once the thread is
    active; under an unanswered message it is invisible and unannounced."""
    web = FakeWeb(conversations_replies={"messages": [{"ts": "100.1", "text": "root"}]})
    await _sc(web).whisper_notice(_ref(root="100.1"), "U9", "Sign in first.")
    assert web.last("chat_postEphemeral")["thread_ts"] is None
    assert web.last("conversations_replies") == {"channel": "C1", "ts": "100.1", "limit": 2}
    web = FakeWeb(conversations_replies={"messages": [{"ts": "100.1"}, {"ts": "100.2"}]}, chat_postEphemeral={"message_ts": "100.9"})
    client = _sc(web)
    await client.whisper_notice(_ref(root="100.1"), "U9", "Sign in first.")
    assert web.last("chat_postEphemeral")["thread_ts"] == "100.1"
    from crucible.ports.chat.types import ApprovalCard

    await client.whisper_confirmation(_ref(root="100.1"), "U9", ApprovalCard(agent="a", headline="h", title="", tool="t"), [], callback_url="")
    assert web.last("chat_postEphemeral")["thread_ts"] == "100.1"
    web = FakeWeb()
    web.raise_on["conversations_replies"] = SlackApiError("x", {"error": "missing_scope"})
    await _sc(web).whisper_notice(_ref(root="100.1"), "U9", "Sign in first.")
    assert web.last("chat_postEphemeral")["thread_ts"] == "100.1"  # the API would not tell: as before


async def test_the_agent_session_status_is_set_in_a_direct_message_only() -> None:
    web = FakeWeb()
    client = SlackChatClient(web, agent_sessions=True)  # type: ignore[arg-type]
    await client.set_busy(_ref(channel="D1", root="100.1"), True)
    assert web.last("api_call")["json"]["thread_ts"] == "100.1"
    await client.set_busy(_ref(channel="C9", root="100.1"), True)  # a channel's thread: everyone would see it
    assert len(web.all("api_call")) == 1


class _RefusesBlocks(FakeWeb):
    """A Slack that refuses every post carrying blocks and takes text."""

    def __getattr__(self, method_name: str):
        inner = super().__getattr__(method_name)

        async def method(**kwargs):
            if method_name == "chat_postMessage" and "blocks" in kwargs:
                self.calls.append((method_name, kwargs))
                raise SlackApiError("invalid_blocks", {"ok": False, "error": "invalid_blocks"})
            return await inner(**kwargs)

        return method


async def test_a_post_slack_refuses_as_blocks_goes_as_text_and_the_rest_as_blocks(caplog) -> None:
    web = _RefusesBlocks()
    with caplog.at_level("WARNING"):
        await _sc(web).post_reply(_ref(), "Before\n\n| A | B |\n|---|---|\n| x | 2 |")
    calls = web.all("chat_postMessage")
    # The blocks post failed, then the same Markdown went the text way (the table flattened): the answer arrived.
    assert "blocks" in calls[0] and calls[0]["text"].startswith("Before")
    assert "blocks" not in calls[1] and calls[1]["text"] == "Before\n\n• *x*\n    B: 2"
    assert any("refused the reply's blocks (invalid_blocks)" in r.message for r in caplog.records)


async def test_blocks_that_cannot_be_built_go_as_text(monkeypatch, caplog) -> None:
    import crucible.gateways.slack.client as client_module

    def broken(markdown: str):
        raise RuntimeError("boom")

    monkeypatch.setattr(client_module, "reply_posts", broken)
    web = FakeWeb()
    with caplog.at_level("WARNING"):
        await _sc(web).post_reply(_ref(), "**hi**")
    kw = web.last("chat_postMessage")
    assert "blocks" not in kw and kw["text"] == "*hi*"
    assert any("could not be built" in r.message for r in caplog.records)
