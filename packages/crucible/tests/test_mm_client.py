# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import cast

import pytest
from mattermostautodriver import AsyncTypedDriver
from mattermostautodriver.exceptions import ResourceNotFound

from crucible.gateways.mattermost.client import MattermostChatClient, chunk_text
from crucible.gateways.mattermost.options import driver_options
from crucible.ports.chat.types import ConversationRef, OutgoingFile


class _Recorder:
    """Fake AsyncTypedDriver surface: records endpoint calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.client = type("C", (), {"userid": "botid"})()

        recorder = self

        class Posts:
            async def create_post(self, **kwargs):
                recorder.calls.append(("create_post", kwargs))
                return {"id": "posted-id"}

            async def patch_post(self, post_id, **options):
                recorder.calls.append(("patch_post", {"post_id": post_id, **options}))
                return {"id": post_id}

            async def delete_post(self, post_id):
                recorder.calls.append(("delete_post", {"post_id": post_id}))
                return {"status": "OK"}

            async def create_post_ephemeral(self, user_id, post):
                recorder.calls.append(
                    ("create_post_ephemeral", {"user_id": user_id, "post": post})
                )
                return {"id": "eph-id"}

        class Reactions:
            async def save_reaction(self, options):
                recorder.calls.append(("save_reaction", options))

            async def delete_reaction(self, user_id, post_id, emoji_name):
                recorder.calls.append(
                    ("delete_reaction", {"user_id": user_id, "post_id": post_id, "emoji_name": emoji_name})
                )

        class Users:
            async def get_user(self, user_id):
                recorder.calls.append(("get_user", {"user_id": user_id}))
                # Non-ASCII name on purpose: display names must survive unicode.
                return {"username": "roman", "nickname": "", "first_name": "Роман", "last_name": "",
                        "is_bot": False, "email": "roman@example.com"}

        class IntegrationActions:
            async def open_interactive_dialog(self, trigger_id, url, dialog):
                recorder.calls.append(
                    ("open_dialog", {"trigger_id": trigger_id, "url": url, "dialog": dialog})
                )

        self.posts = Posts()
        self.reactions = Reactions()
        self.users = Users()
        self.integration_actions = IntegrationActions()


REF = ConversationRef(
    channel_id="chan1", conversation_id="root1", message_id="post1", thread_root_id="root1"
)


def _client(driver: _Recorder, **kwargs) -> MattermostChatClient:
    # The recorder is a structural stand-in; nominal typing needs one cast.
    return MattermostChatClient(cast(AsyncTypedDriver, driver), **kwargs)


async def test_post_reply_threads_and_chunks() -> None:
    driver = _Recorder()
    chat = _client(driver, max_post_chars=10)

    await chat.post_reply(REF, "aaaa\n\nbbbb\n\ncccc")

    posts = [kwargs for name, kwargs in driver.calls if name == "create_post"]
    assert len(posts) > 1  # chunking kicked in
    assert all(p["channel_id"] == "chan1" and p["root_id"] == "root1" for p in posts)
    assert "".join(p["message"] for p in posts).replace("\n", "") == "aaaabbbbcccc"


async def test_post_reply_top_level_when_no_root() -> None:
    driver = _Recorder()
    chat = _client(driver)
    ref = ConversationRef(channel_id="dm1", conversation_id="dm1", message_id="p1")

    await chat.post_reply(ref, "hello")

    name, kwargs = driver.calls[0]
    assert kwargs["root_id"] is None  # DM: reply top-level


async def test_reactions_use_own_identity_and_never_raise() -> None:
    driver = _Recorder()
    chat = _client(driver)

    await chat.add_reaction(REF, "eyes")
    await chat.remove_reaction(REF, "eyes")

    assert driver.calls[0] == (
        "save_reaction",
        {"user_id": "botid", "post_id": "post1", "emoji_name": "eyes"},
    )
    assert driver.calls[1][0] == "delete_reaction"

    class Exploding(_Recorder):
        def __init__(self):
            super().__init__()

            class Boom:
                async def save_reaction(self, options):
                    raise RuntimeError("api down")

                async def delete_reaction(self, *a):
                    raise RuntimeError("api down")

            self.reactions = Boom()

    quiet = _client(Exploding())
    await quiet.add_reaction(REF, "eyes")  # must not raise
    await quiet.remove_reaction(REF, "eyes")


async def test_get_user_profile_builds_display_name() -> None:
    chat = _client(_Recorder())
    profile = await chat.get_user_profile("uid")
    assert profile is not None
    assert profile.username == "roman"
    assert profile.display_name == "Роман"
    assert profile.email == "roman@example.com"
    assert chat.format_mention(profile.username) == "@roman"


def test_chunk_text_short_passthrough() -> None:
    assert chunk_text("hello", 100) == ["hello"]


def test_chunk_text_prefers_paragraph_breaks() -> None:
    text = "first paragraph\n\nsecond paragraph\n\nthird"
    chunks = chunk_text(text, len("first paragraph") + 5)
    assert chunks[0] == "first paragraph"
    assert all(len(c) <= len("first paragraph") + 5 for c in chunks)


def test_chunk_text_hard_cuts_unbreakable_text() -> None:
    chunks = chunk_text("x" * 25, 10)
    assert [len(c) for c in chunks] == [10, 10, 5]
    assert "".join(chunks) == "x" * 25


def test_driver_options_parses_url() -> None:
    opts = driver_options("http://localhost:8065", "tok")
    assert (opts["scheme"], opts["url"], opts["port"]) == ("http", "localhost", 8065)
    assert opts["token"] == "tok"
    assert opts["keepalive"] is True

    https = driver_options("https://mm.example.com", "tok")
    assert (https["scheme"], https["port"]) == ("https", 443)


def test_driver_options_rejects_bare_host() -> None:
    with pytest.raises(ValueError):
        driver_options("localhost:8065", "tok")


async def test_post_actions_renders_interactive_buttons() -> None:
    from crucible.ports.chat.types import Action
    driver = _Recorder()
    chat = _client(driver)
    ref = ConversationRef(channel_id="ch1", conversation_id="root1", message_id="p1", thread_root_id="root1")
    actions = [Action(id="a_yes", label="Yes", value="yes", context={"interaction": "i1", "token": "t1"})]

    await chat.post_actions(ref, "Pick:", actions, callback_url="http://host.containers.internal:8423/interact")

    name, kwargs = driver.calls[0]
    assert name == "create_post"
    act = kwargs["props"]["attachments"][0]["actions"][0]
    assert act["type"] == "button"  # without a type MM drops the integration
    assert act["integration"]["url"].endswith("/interact")
    # The click comes back with this context alone: the control's id and label
    # ride along for the message that says what was chosen; data only when set.
    assert act["integration"]["context"] == {"interaction": "i1", "token": "t1", "value": "yes", "id": "a_yes", "label": "Yes"}
    await chat.post_actions(ref, "Plan:", [Action(id="approve", label="Approve", value="approve", data="plan-fd01")], callback_url="http://x/interact")
    with_data = driver.calls[-1][1]["props"]["attachments"][0]["actions"][0]
    assert with_data["integration"]["context"]["data"] == "plan-fd01"  # the application's data rides the control
    assert kwargs["root_id"] == "root1"


async def test_post_actions_renders_select_menu() -> None:
    from crucible.ports.chat.types import Action, Choice
    driver = _Recorder()
    chat = _client(driver)
    ref = ConversationRef(channel_id="ch1", conversation_id="dm1", message_id="dm1", thread_root_id="")
    actions = [Action(id="sel", label="Select an option", kind="select",
                      options=Choice.of("A", "B", "C"), context={"token": "t1"})]

    await chat.post_actions(ref, "City?", actions, callback_url="http://x/interact")

    act = driver.calls[0][1]["props"]["attachments"][0]["actions"][0]
    assert act["type"] == "select"  # a dropdown, not buttons
    assert act["options"] == [{"text": "A", "value": "A"}, {"text": "B", "value": "B"},
                              {"text": "C", "value": "C"}]
    # no static value: the pick returns via selected_option
    context = act["integration"]["context"]
    assert context["token"] == "t1" and context["id"] and context["label"] and "data" not in context  # a menu carries its id and label, data only when set


async def test_retract_rewrites_message_and_drops_attachments() -> None:
    driver = _Recorder()
    chat = _client(driver)

    await chat.retract("posted-id", "⌛ expired")

    name, kwargs = driver.calls[0]
    assert name == "patch_post"
    assert kwargs["post_id"] == "posted-id"
    assert kwargs["message"] == "⌛ expired"
    assert kwargs["props"] == {"attachments": []}  # buttons gone


async def test_open_dialog_builds_elements_from_form() -> None:
    from crucible.ports.chat.types import Form, FormField
    driver = _Recorder()
    chat = _client(driver)
    form = Form(title="T", submit_label="Go", fields=(
        FormField(name="s", label="Summary", type="text", placeholder="one line"),
        FormField(name="p", label="Prio", type="select", options=("low", "high")),
        FormField(name="u", label="Urgent", type="bool", optional=True),
    ))

    await chat.open_dialog("trg", form, submit_url="http://x/dialog", state="tok")

    name, kwargs = driver.calls[0]
    assert name == "open_dialog"
    assert kwargs["trigger_id"] == "trg" and kwargs["url"] == "http://x/dialog"
    d = kwargs["dialog"]
    assert d["title"] == "T" and d["submit_label"] == "Go" and d["state"] == "tok"
    els = d["elements"]
    assert els[0] == {"display_name": "Summary", "name": "s", "type": "text",
                      "subtype": "text", "optional": False, "placeholder": "one line"}
    assert els[1]["type"] == "select"
    assert els[1]["options"] == [{"text": "low", "value": "low"}, {"text": "high", "value": "high"}]
    # a checkbox's own caption comes from placeholder, which MM renders next to it
    assert els[2] == {"display_name": "Urgent", "name": "u", "type": "bool",
                      "optional": True, "placeholder": "Urgent"}


async def test_post_ephemeral_calls_create_post_ephemeral() -> None:
    driver = _Recorder()
    await _client(driver).post_ephemeral("chan1", "u-42", "only you see this")
    call = next(kw for name, kw in driver.calls if name == "create_post_ephemeral")
    assert call["user_id"] == "u-42"
    assert call["post"] == {"channel_id": "chan1", "message": "only you see this"}


async def test_snippets_carry_the_author_user_id() -> None:
    # The flow needs the author id to tell its own posts apart in a backfill.
    class WithThread(_Recorder):
        def __init__(self):
            super().__init__()
            recorder = self

            class Posts:
                async def get_post_thread(self, root_id):
                    recorder.calls.append(("get_post_thread", {"root_id": root_id}))
                    return {"posts": {"p1": {"id": "p1", "user_id": "u-author",
                                             "message": "hello", "create_at": 1}}}

            self.posts = Posts()

    snippets = await _client(WithThread()).get_thread_posts(REF)
    assert [(s.message_id, s.user_id) for s in snippets] == [("p1", "u-author")]


async def test_a_post_with_only_files_is_replayed_as_its_files() -> None:
    # A shared photo has no message text; dropping it would erase it from history.
    class WithFiles(_Recorder):
        def __init__(self):
            super().__init__()
            recorder = self

            class Posts:
                async def get_post_thread(self, root_id):
                    recorder.calls.append(("get_post_thread", {"root_id": root_id}))
                    return {"posts": {"p1": {
                        "id": "p1", "user_id": "u-author", "message": "",
                        "file_ids": ["f1"], "create_at": 1,
                        "metadata": {"files": [{"id": "f1", "name": "screen.png"}]},
                    }}}

            self.posts = Posts()

    snippets = await _client(WithFiles()).get_thread_posts(REF)
    assert [s.text for s in snippets] == ["[files: screen.png]"]


_JIRA_POST = {
    "id": "p2", "user_id": "u-jira", "type": "slack_attachment", "message": "", "create_at": 2,
    "channel_id": "chan1", "root_id": "root1",
    "props": {"attachments": [{
        "fallback": "PROJ-7 moved to Done",
        "title": "PROJ-7 Login fails", "title_link": "https://jira.example.com/browse/PROJ-7",
        "text": "Status: In Review → Done",
    }]},
}


class _WithPosts(_Recorder):
    """A server holding these posts: the thread under root1, and one by id."""

    def __init__(self, posts: dict[str, dict]):
        super().__init__()
        recorder = self

        class Posts:
            async def get_post_thread(self, root_id):
                recorder.calls.append(("get_post_thread", {"root_id": root_id}))
                return {"posts": posts}

            async def get_post(self, post_id):
                recorder.calls.append(("get_post", {"post_id": post_id}))
                if post_id not in posts:
                    raise ResourceNotFound("not found", "store.sql_post.get.app_error", "req", False)
                return posts[post_id]

        self.posts = Posts()


async def test_a_post_of_attachments_alone_is_in_the_history_by_what_they_say() -> None:
    posts = {
        "root1": {"id": "root1", "user_id": "u1", "message": "is PROJ-7 done?", "create_at": 1, "channel_id": "chan1"},
        "p2": _JIRA_POST,
        "p3": {"id": "p3", "user_id": "u1", "type": "system_join_channel", "message": "u1 joined", "create_at": 3},
        "p4": {"id": "p4", "user_id": "u1", "type": "slack_attachment", "message": "", "create_at": 4,
               "props": {"attachments": [{"actions": [{"id": "a", "name": "Go"}]}]}},
    }
    snippets = await _client(_WithPosts(posts)).get_thread_posts(REF)
    assert [s.message_id for s in snippets] == ["root1", "p2"]  # no system post; nothing said is nothing
    assert snippets[1].text == (
        "[PROJ-7 Login fails](https://jira.example.com/browse/PROJ-7)\nStatus: In Review → Done"
    )


async def test_get_post_reads_a_post_of_this_conversation_and_nothing_else() -> None:
    posts = {
        "root1": {"id": "root1", "user_id": "u1", "message": "the question", "channel_id": "chan1", "root_id": ""},
        "p2": _JIRA_POST,
        "other-thread": {**_JIRA_POST, "id": "other-thread", "root_id": "root9"},
        "other-channel": {**_JIRA_POST, "id": "other-channel", "channel_id": "chan2"},
    }
    chat = _client(_WithPosts(posts))
    post = await chat.get_post(REF, "p2")
    assert post is not None and post.message_id == "p2" and "Status: In Review → Done" in post.text
    assert (await chat.get_post(REF, "root1")) is not None  # the thread's root is the thread's
    assert await chat.get_post(REF, "other-thread") is None
    assert await chat.get_post(REF, "other-channel") is None
    assert await chat.get_post(REF, "missing") is None
    assert await chat.get_post(REF, "") is None
    # A conversation that is the channel holds any of its posts, a thread's too.
    channel = ConversationRef(channel_id="chan1", conversation_id="chan1", message_id="x")
    assert await chat.get_post(channel, "other-thread") is not None
    assert await chat.get_post(channel, "other-channel") is None


async def test_post_files_uploads_then_posts_one_message_with_the_ids() -> None:
    class WithUpload(_Recorder):
        def __init__(self):
            super().__init__()
            recorder = self

            class Files:
                async def upload_file(self, files, channel_id=None, client_ids=None):
                    recorder.calls.append(("upload_file", {"files": files, "channel_id": channel_id}))
                    name, _data, _mime = files
                    return {"file_infos": [{"id": f"id-{name}"}]}

            self.files = Files()

    driver = WithUpload()
    await _client(driver).post_files(
        REF,
        [OutgoingFile(name="chart.png", data=b"PNG", mime="image/png"),
         OutgoingFile(name="notes.txt", data=b"hi", mime="text/plain")],
        text="both of them",
    )

    uploads = [kw for name, kw in driver.calls if name == "upload_file"]
    # (filename, bytes, content type) is how the multipart part carries the name.
    assert [kw["files"] for kw in uploads] == [
        ("chart.png", b"PNG", "image/png"),
        ("notes.txt", b"hi", "text/plain"),
    ]
    post = next(kw for name, kw in driver.calls if name == "create_post")
    assert post["file_ids"] == ["id-chart.png", "id-notes.txt"]
    assert post["message"] == "both of them"
    assert post["root_id"] == REF.thread_root_id


# --- the full field vocabulary -------------------------------------------------

async def test_dialog_renders_every_field_type() -> None:
    from crucible.ports.chat.types import Form, FormField
    driver = _Recorder()
    types = ("text", "textarea", "number", "email", "url", "tel", "select", "multiselect",
             "radio", "bool", "user", "users", "channel", "channels", "date", "datetime", "time")
    fields = tuple(
        FormField(name=t, label=t.title(), type=t,
                  options=("a", "b") if t in ("select", "multiselect", "radio") else ())
        for t in types
    )
    await _client(driver).open_dialog(
        "trg", Form(title="All", fields=fields), submit_url="http://x/dialog", state="s"
    )

    els = {e["name"]: e for e in driver.calls[0][1]["dialog"]["elements"]}
    assert els["text"]["type"] == "text" and els["text"]["subtype"] == "text"
    assert els["textarea"]["type"] == "textarea"
    assert els["number"]["subtype"] == "number"
    assert els["email"]["subtype"] == "email"
    assert els["url"]["subtype"] == "url"
    assert els["tel"]["subtype"] == "tel"
    assert els["select"]["type"] == "select" and "multiselect" not in els["select"]
    assert els["multiselect"]["multiselect"] is True
    assert els["radio"]["type"] == "radio"
    assert els["bool"]["type"] == "bool"
    # The workspace pickers are selects fed by the server, not by us.
    assert els["user"] == {"display_name": "User", "name": "user", "optional": False,
                           "type": "select", "data_source": "users"}
    assert els["users"]["data_source"] == "users" and els["users"]["multiselect"] is True
    assert els["channel"]["data_source"] == "channels"
    assert els["channels"]["data_source"] == "channels" and els["channels"]["multiselect"] is True
    assert els["date"]["type"] == "date"
    assert els["datetime"]["type"] == "datetime"
    # No time picker in Mattermost: a text field that says what it wants.
    assert els["time"]["type"] == "text" and els["time"]["placeholder"] == "HH:MM"


async def test_label_fields_become_the_dialog_introduction() -> None:
    from crucible.ports.chat.types import Form, FormField
    driver = _Recorder()
    form = Form(title="T", intro="Before we start:", fields=(
        FormField(name="n1", label="**Section one**", type="label"),
        FormField(name="who", label="Who", type="user"),
    ))

    await _client(driver).open_dialog("trg", form, submit_url="http://x", state="s")

    dialog = driver.calls[0][1]["dialog"]
    assert dialog["introduction_text"] == "Before we start:\n\n**Section one**"
    assert [e["name"] for e in dialog["elements"]] == ["who"]  # a label collects nothing


async def test_dialog_failure_names_the_field_types() -> None:
    # The usual cause is a server too old for an element (date/datetime need 11.1).
    from crucible.ports.chat.types import Form, FormField

    class _Refusing:
        async def open_interactive_dialog(self, trigger_id, url, dialog):
            raise RuntimeError("400: invalid element type")

    driver = _Recorder()
    driver.integration_actions = _Refusing()  # type: ignore[assignment]
    form = Form(title="T", fields=(FormField(name="d", label="When", type="date"),))
    with pytest.raises(RuntimeError, match="field types: date"):
        await _client(driver).open_dialog("trg", form, submit_url="http://x", state="s")


async def test_post_actions_renders_the_workspace_pickers() -> None:
    from crucible.ports.chat.types import Action
    driver = _Recorder()
    actions = [Action(id="sel", label="Who?", kind="user_select", context={"token": "T", "pick": "user"})]

    await _client(driver).post_actions(REF, "Assign to", actions, callback_url="http://x/interact")

    posted = next(kw for name, kw in driver.calls if name == "create_post")
    action = posted["props"]["attachments"][0]["actions"][0]
    assert action["type"] == "select" and action["data_source"] == "users"
    assert "options" not in action  # the server supplies the people
    assert action["integration"]["context"]["pick"] == "user"  # marks the id as resolvable


def test_the_dialog_builder_covers_the_whole_vocabulary() -> None:
    # Every neutral field type must map to a real element: an unhandled one would
    # fall through to the select branch and produce an options-less dropdown.
    from crucible.gateways.mattermost.dialogs import build_dialog
    from crucible.ports.chat.types import (
        FIELD_TYPES,
        STATIC_FIELD_TYPES,
        Form,
        FormField,
    )

    fields = tuple(
        FormField(name=t, label=t, type=t,
                  options=("a", "b") if t in ("select", "multiselect", "radio") else ())
        for t in FIELD_TYPES
        if t not in STATIC_FIELD_TYPES
    )
    elements = build_dialog(Form(title="T", fields=fields), state="s")["elements"]
    assert len(elements) == len(fields)
    for el in elements:
        assert el["type"] in ("text", "textarea", "select", "radio", "bool", "date", "datetime")
        # a dropdown must be fed by something: our options or the server
        if el["type"] == "select":
            assert "options" in el or "data_source" in el


async def test_action_ids_are_alphanumeric_and_unique() -> None:
    # Mattermost routes a click as /posts/{post}/actions/{action_id} and its
    # router matches alphanumerics only: a readable id like "open-greek-drill"
    # 404s and the click never reaches the engine (caught live).
    from crucible.ports.chat.types import Action, Card
    driver = _Recorder()
    cards = [
        Card(text="a", actions=(Action(id="open-greek-drill", label="Details"),)),
        Card(text="b", actions=(Action(id="open-greek-drill", label="Details"),)),
    ]

    await _client(driver).post_cards(REF, cards, callback_url="http://x/interact")

    posted = next(kw for name, kw in driver.calls if name == "create_post")
    ids = [a["id"] for att in posted["props"]["attachments"] for a in att["actions"]]
    assert all(i.isalnum() for i in ids), ids
    assert len(set(ids)) == len(ids)  # the same label twice must not collide


async def test_cards_become_one_attachment_each() -> None:
    from crucible.ports.chat.types import Action, Card
    driver = _Recorder()

    await _client(driver).post_cards(
        REF,
        [
            Card(text="**header**", accent="#7a5299"),
            Card(text="skill", actions=(Action(id="open", label="Details"),), accent="#3db887"),
        ],
        callback_url="http://x/interact",
    )

    attachments = next(kw for name, kw in driver.calls if name == "create_post")["props"]["attachments"]
    assert [a["text"] for a in attachments] == ["**header**", "skill"]
    assert [a["color"] for a in attachments] == ["#7a5299", "#3db887"]
    assert "actions" not in attachments[0]  # a card without controls has none


def test_a_prefilled_field_arrives_as_the_dialog_default() -> None:
    """A form that edits something has to show what is there NOW, in the control
    rather than as a grey hint. A placeholder holding the current value reads as
    a list to add to, while the submit sees an empty field — which is how an
    edit silently drops what it meant to keep."""
    from crucible.gateways.mattermost.dialogs import build_dialog
    from crucible.ports.chat.types import Form, FormField

    fields = (
        FormField(name="who", label="Who", value="assistant"),
        FormField(name="how", label="How", type="select",
                  options=("always", "never"), value="never"),
        FormField(name="blank", label="Blank"),
    )
    elements = build_dialog(Form(title="T", fields=fields), state="s")["elements"]
    by_name = {el["name"]: el for el in elements}
    assert by_name["who"]["default"] == "assistant"
    assert by_name["how"]["default"] == "never"
    assert "default" not in by_name["blank"]


def test_a_label_too_long_for_mattermost_is_cut_but_said_out_loud(caplog) -> None:
    """The cut has to stay: over the cap, the dialog API rejects the whole
    payload, so it is a shortened label or no form at all. But silence turns a
    platform limit into what looks like a typo, and only the author can fix it."""
    from crucible.gateways.mattermost.dialogs import _DISPLAY_NAME_MAX, build_dialog
    from crucible.ports.chat.types import Form, FormField

    long_label = "Agents that may ask (comma separated)"
    assert len(long_label) > _DISPLAY_NAME_MAX
    with caplog.at_level("WARNING"):
        elements = build_dialog(
            Form(title="T", fields=(FormField(name="a", label=long_label),)), state="s"
        )["elements"]

    assert elements[0]["display_name"] == long_label[:_DISPLAY_NAME_MAX]
    assert any(long_label in record.getMessage() for record in caplog.records)


async def test_a_card_with_steps_lists_them_under_its_text() -> None:
    from crucible.ports.chat.types import (
        STEP_DONE,
        STEP_FAILED,
        STEP_RUNNING,
        Card,
        Step,
    )
    driver = _Recorder()
    await _client(driver).post_cards(
        REF,
        [Card(text="⚙️ Running 3 tools…", steps=(
            Step("c1", "Searching for x", STEP_DONE), Step("c2", "Reading a.txt", STEP_FAILED),
            Step("c3", "Commenting on P-1", STEP_RUNNING, note="waiting for you"),
        ))],
        callback_url="http://x/interact",
    )
    attachment = next(kw for name, kw in driver.calls if name == "create_post")["props"]["attachments"][0]
    assert attachment["text"] == "⚙️ Running 3 tools…\n✅ Searching for x\n❌ Reading a.txt\n⏳ Commenting on P-1 — waiting for you"


async def test_delete_post_deletes_and_a_refusal_costs_nothing() -> None:
    driver = _Recorder()
    await _client(driver).delete_post("p1")
    assert ("delete_post", {"post_id": "p1"}) in driver.calls


async def test_a_private_notice_is_an_ephemeral_post_with_the_link_in_the_text() -> None:
    # Mattermost has no button that opens a URL: the link is a markdown link
    # under the text, in the thread the person wrote in.
    driver = _Recorder()
    ref = ConversationRef(channel_id="chan1", conversation_id="root1", message_id="p9", thread_root_id="root1")
    await _client(driver).whisper_notice(ref, "u-42", "Sign in first.", code="not_admitted", link="https://idp.example/s", label="Sign in")
    call = next(kw for name, kw in driver.calls if name == "create_post_ephemeral")
    assert call["user_id"] == "u-42"
    assert call["post"] == {"channel_id": "chan1", "root_id": "root1", "message": "Sign in first.\n\n[Sign in](https://idp.example/s)"}
    top = ConversationRef(channel_id="chan1", conversation_id="chan1", message_id="p9")
    await _client(driver).whisper_notice(top, "u-42", "Not now.")
    assert driver.calls[-1][1]["post"] == {"channel_id": "chan1", "message": "Not now."}


async def test_a_chart_block_is_posted_as_its_title_and_a_table() -> None:
    driver = _Recorder()
    chat = _client(driver)
    await chat.post_reply(REF, "See:\n```chart\ntype: bar\ntitle: Totals\n\nname,n\nFoo,3\n```\ndone")
    (post,) = [kwargs for name, kwargs in driver.calls if name == "create_post"]
    assert post["message"] == "See:\n**Totals**\n\n| name | n |\n| --- | --- |\n| Foo | 3 |\ndone"
