# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""open_form: Form (de)serialization, InteractionService, and the receiver dialog paths."""

from dataclasses import replace
from pathlib import Path

import aiohttp

from crucible.approvals import APPROVAL_KEY, PendingApprovals
from crucible.approvals.controls import answers_said
from crucible.gateways.mattermost import MattermostCallbackCodec
from crucible.interactions import InteractionDispatcher, InteractionsServer
from crucible.interactions.callbacks import WHISPERED_KEY, CardFormState
from crucible.interactions.pending_ui import PendingUiRequests
from crucible.interactions.ports import FormHandlers
from crucible.interactions.service import InteractionService
from crucible.ports.chat.interactions import form_from_json, form_to_json
from crucible.ports.chat.types import (
    CARD_INPUTS_GONE_TEXT,
    CARD_INPUTS_INVALID_TEXT,
    CHANGE_INPUTS_VALUE,
    KIND_DM,
    Action,
    Choice,
    ConversationRef,
    Form,
    FormField,
)
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.chat import FakeChat
from crucible.testing.presence import presence_of


def _form() -> Form:
    return Form(
        title="Bug report", intro="Fill this in", submit_label="Send",
        fields=(
            FormField(name="summary", label="Summary", type="text", placeholder="one line"),
            FormField(name="details", label="Details", type="textarea", optional=True),
            FormField(name="prio", label="Priority", type="select", options=("low", "high")),
            FormField(name="urgent", label="Urgent", type="bool", optional=True),
        ),
    )


def test_form_json_roundtrip() -> None:
    assert form_from_json(form_to_json(_form())) == _form()


class FakePoster(FakeChat):
    """A full ChatClient fake; records posted widgets under ``posted`` and opened
    dialogs under ``dialogs`` (inherited)."""

    def __init__(self) -> None:
        super().__init__()
        self.posted: list[tuple] = []

    async def post_actions(self, ref: ConversationRef, text, actions: list[Action], *, callback_url) -> str:
        self.posted.append((ref, text, actions, callback_url))
        return "pid"


async def test_form_service_registers_spec_and_posts_button(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    try:
        rec, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        svc = InteractionService(presence_of(poster), store, store, store, callback_url="http://x/interact")
        assert await svc.open_form("assistant", rec.runtime_session_id, _form()) is True

        _, text, actions, _ = poster.posted[0]
        assert text == "Fill this in"  # the intro
        token = actions[0].context["form"]  # marks a form-open click
        stored = await store.get_form(token)
        assert stored is not None and stored.conversation_id == "dm1"
        assert form_from_json(stored.spec).title == "Bug report"
    finally:
        await store.close()


async def test_form_service_unknown_session_returns_false(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        svc = InteractionService(presence_of(FakePoster()), store, store, store, callback_url="http://x/i")
        assert await svc.open_form("assistant", "no-session", _form()) is False
    finally:
        await store.close()


class SinkSpy:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit(self, msg, chat) -> None:
        self.submitted.append(msg)


async def _server(
    store, poster, handlers=None
) -> tuple[InteractionsServer, SinkSpy]:
    spy = SinkSpy()
    dispatcher = InteractionDispatcher(
        # Same client on both sides: the dispatcher retires the button through the
        # agent's chat client, and the test reads it back off the poster.
        store, presence_of(poster, sink=spy), PendingUiRequests(), store,
        handlers=handlers,
    )
    server = InteractionsServer(
        dispatcher, MattermostCallbackCodec(), presence_of(poster),
        host="127.0.0.1", port=0, dialog_submit_url="http://x/dialog",
    )
    await server.start()
    return server, spy


async def _post_form(store, poster) -> str:
    rec, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
    svc = InteractionService(presence_of(poster), store, store, store, callback_url="http://x/interact")
    await svc.open_form("assistant", rec.runtime_session_id, _form())
    return poster.posted[0][2][0].context["form"]


async def test_open_click_opens_dialog_with_trigger(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    server, _spy = await _server(store, poster)
    try:
        token = await _post_form(store, poster)
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/interact",
                json={"trigger_id": "trg-123", "context": {"form": token}},
            ) as resp:
                assert resp.status == 200

        assert len(poster.dialogs) == 1
        trg, form, submit_url, state = poster.dialogs[0]
        assert trg == "trg-123" and state == token and submit_url == "http://x/dialog"
        assert form.title == "Bug report"
        assert await store.get_form(token) is not None  # not consumed until submit
    finally:
        await server.stop()
        await store.close()


async def test_dialog_submission_feeds_back_and_consumes(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    server, spy = await _server(store, poster)
    try:
        token = await _post_form(store, poster)
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/dialog",
                json={"type": "dialog_submission", "state": token, "cancelled": False,
                      "user_id": "u", "submission": {
                          "summary": "crash", "details": "", "prio": "high", "urgent": True}},
            ) as resp:
                assert resp.status == 200

        assert len(spy.submitted) == 1
        text = spy.submitted[0].text
        assert "crash" in text and "high" in text and "yes" in text  # bool -> yes
        assert spy.submitted[0].synthetic is True
        assert await store.get_form(token) is None  # one-shot: consumed
        # The button is struck off its own message: the form is answered, and a
        # second click would find nothing to open.
        assert poster.retracted == [("pid", "✅ Submitted.")]  # the button's own post
    finally:
        await server.stop()
        await store.close()


async def test_dialog_cancel_keeps_the_form_open_for_a_second_try(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    server, spy = await _server(store, poster)
    try:
        token = await _post_form(store, poster)
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/dialog",
                json={"type": "dialog_submission", "state": token, "cancelled": True,
                      "submission": {}},
            ) as resp:
                assert resp.status == 200

        assert spy.submitted == []  # cancel -> nothing fed back
        # …but the form survives: closing the modal by accident must not cost the
        # user the button.
        assert await store.get_form(token) is not None
        assert poster.retracted == []
    finally:
        await server.stop()
        await store.close()


# --- the extended field vocabulary --------------------------------------------

async def test_open_button_wears_the_form_s_own_label(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    try:
        rec, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        svc = InteractionService(presence_of(poster), store, store, store, callback_url="http://x/i")

        await svc.open_form("assistant", rec.runtime_session_id, _form())
        assert poster.posted[0][2][0].label == "📝 Fill in…"  # engine default

        titled = Form(title="Bug", fields=_form().fields, open_label="Report a bug")
        await svc.open_form("assistant", rec.runtime_session_id, titled)
        assert poster.posted[1][2][0].label == "Report a bug"
    finally:
        await store.close()


def test_form_json_roundtrip_carries_every_attribute() -> None:
    form = Form(title="T", open_label="Report a bug", fields=(
        FormField(name="tags", label="Tags", type="multiselect", options=("a", "b"),
                  help_text="as many as apply", placeholder="pick", optional=True),
        FormField(name="who", label="Who", type="user"),
        FormField(name="note", label="*heads up*", type="label"),
    ))
    assert form_from_json(form_to_json(form)) == form


async def test_submission_resolves_people_and_channels(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    # The sink's chat is what the dispatcher resolves ids through.
    chat = FakeChat()
    chat.channel_names["c-77"] = "incidents"
    spy = SinkSpy()
    dispatcher = InteractionDispatcher(
        store, presence_of(chat, sink=spy), PendingUiRequests(), store
    )
    server = InteractionsServer(
        dispatcher, MattermostCallbackCodec(), presence_of(poster),
        host="127.0.0.1", port=0, dialog_submit_url="http://x/dialog",
    )
    await server.start()
    try:
        form = Form(title="Assign", fields=(
            FormField(name="note", label="*fill this in*", type="label"),
            FormField(name="who", label="Assignee", type="user"),
            FormField(name="team", label="Reviewers", type="users"),
            FormField(name="where", label="Channel", type="channel"),
            FormField(name="tags", label="Tags", type="multiselect", options=("a", "b")),
            FormField(name="urgent", label="Urgent", type="bool"),
        ))
        rec, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        svc = InteractionService(presence_of(poster), store, store, store, callback_url="http://x/i")
        await svc.open_form("assistant", rec.runtime_session_id, form)
        token = poster.posted[0][2][0].context["form"]

        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/dialog",
                json={"state": token, "cancelled": False, "user_id": "u", "submission": {
                    "who": "u-1", "team": "u-1,u-2", "where": "c-77",
                    "tags": "a, b", "urgent": True}},
            ) as resp:
                assert resp.status == 200

        text = spy.submitted[0].text
        assert "- Assignee: @alice (u-1)" in text  # id resolved, id kept
        assert "- Reviewers: @alice (u-1), @alice (u-2)" in text
        assert "- Channel: ~incidents (c-77)" in text
        assert "- Tags: a, b" in text
        assert "- Urgent: yes" in text  # MM sends a real boolean
        assert "fill this in" not in text  # a label collects nothing
    finally:
        await server.stop()
        await store.close()


async def test_unresolvable_id_degrades_to_the_raw_value(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    spy = SinkSpy()
    # A chat client with no channel directory at all (e.g. an offline lookup).
    dispatcher = InteractionDispatcher(
        store, presence_of(FakeChat(), sink=spy), PendingUiRequests(), store
    )
    server = InteractionsServer(
        dispatcher, MattermostCallbackCodec(), presence_of(poster),
        host="127.0.0.1", port=0, dialog_submit_url="http://x/dialog",
    )
    await server.start()
    try:
        form = Form(title="T", fields=(FormField(name="where", label="Channel", type="channel"),))
        rec, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
        svc = InteractionService(presence_of(poster), store, store, store, callback_url="http://x/i")
        await svc.open_form("assistant", rec.runtime_session_id, form)
        token = poster.posted[0][2][0].context["form"]

        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/dialog",
                json={"state": token, "cancelled": False, "user_id": "u",
                      "submission": {"where": "c-unknown"}},
            ) as resp:
                assert resp.status == 200

        assert "- Channel: c-unknown" in spy.submitted[0].text  # raw, never blank
    finally:
        await server.stop()
        await store.close()


# --- a form the application answers itself ----------------------------------------


class SpyHandler:
    """A ``FormHandler``: it is called only for forms that named it."""

    def __init__(self, *, explodes: bool = False) -> None:
        self.seen: list[tuple[str, dict, str]] = []
        self._explodes = explodes

    async def handle(self, record, values, user_id: str) -> None:
        self.seen.append((record.token, dict(values), user_id))
        if self._explodes:
            raise RuntimeError("the handler fell over")


def _handlers(name: str, handler) -> FormHandlers:
    registry = FormHandlers()
    registry.register(name, handler)
    return registry


async def _submit(port: int, token: str, submission: dict) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"http://127.0.0.1:{port}/dialog",
            json={"type": "dialog_submission", "state": token, "cancelled": False,
                  "user_id": "u", "submission": submission},
        ) as resp:
            assert resp.status == 200


async def _post_handled_form(store, poster, handler_name: str) -> str:
    """A form written with a handler's name, as an application writes one."""
    token = await _post_form(store, poster)
    record = await store.get_form(token)
    assert record is not None
    await store.delete_form(token)
    await store.create_form(replace(record, handler=handler_name))
    return token


async def test_a_form_names_the_handler_that_answers_it(tmp_path: Path) -> None:
    """Values a form collects for the application must not become a message in
    the conversation — the point of routing, and the case where one of them is
    a credential."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    handler = SpyHandler()
    server, spy = await _server(store, poster, handlers=_handlers("ops", handler))
    try:
        token = await _post_handled_form(store, poster, "ops")
        await _submit(server.port, token, {"summary": "crash", "prio": "high"})

        assert handler.seen == [(token, {"summary": "crash", "prio": "high"}, "u")]
        assert spy.submitted == []  # nothing was fed into the conversation
        assert poster.retracted == []  # and nothing was rewritten
        assert await store.get_form(token) is None  # still one-shot
    finally:
        await server.stop()
        await store.close()


async def test_a_form_with_no_handler_takes_the_agent_path(tmp_path: Path) -> None:
    """The regression that matters for the engine: an unnamed form — every form
    an agent opens — behaves exactly as it did."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    handler = SpyHandler()
    server, spy = await _server(store, poster, handlers=_handlers("ops", handler))
    try:
        token = await _post_form(store, poster)
        await _submit(server.port, token, {"summary": "crash", "prio": "high"})

        assert handler.seen == []  # never consulted
        assert len(spy.submitted) == 1
        assert "crash" in spy.submitted[0].text
        assert poster.retracted == [("pid", "✅ Submitted.")]
    finally:
        await server.stop()
        await store.close()


async def test_a_handler_that_fails_does_not_hand_the_values_on(tmp_path: Path) -> None:
    """The reason routing beats asking. A handler that raised while claiming
    ownership by return value would drop the values into a conversation — and
    for the forms this exists for, that is the one unacceptable outcome."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    server, spy = await _server(
        store, poster, handlers=_handlers("ops", SpyHandler(explodes=True))
    )
    try:
        token = await _post_handled_form(store, poster, "ops")
        await _submit(server.port, token, {"summary": "crash"})

        assert spy.submitted == []
        assert poster.retracted == []
    finally:
        await server.stop()
        await store.close()


async def test_a_form_naming_an_unregistered_handler_is_dropped(tmp_path: Path) -> None:
    """A composition error, and the safe reading of one: the values go nowhere
    rather than to whoever happens to be listening."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    server, spy = await _server(store, poster, handlers=FormHandlers())
    try:
        token = await _post_handled_form(store, poster, "nobody-registered-this")
        await _submit(server.port, token, {"summary": "crash"})

        assert spy.submitted == []
        assert poster.retracted == []
    finally:
        await server.stop()
        await store.close()


async def test_a_form_opened_in_a_direct_message_answered_in_a_thread_puts_its_button_there(tmp_path: Path) -> None:
    from crucible.ports.turn import TurnPlace
    from crucible.turns import TurnRegistry

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    turns = TurnRegistry()
    try:
        rec, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mattermost")
        svc = InteractionService(presence_of(poster), store, store, store, callback_url="http://x/interact", places=turns)
        async with turns.bind(rec.runtime_session_id, None, place=TurnPlace("mattermost", "p1")):
            assert await svc.open_form("assistant", rec.runtime_session_id, _form()) is True
        ref = poster.posted[0][0]
        assert (ref.conversation_id, ref.thread_root_id) == ("dm1", "p1")
        token = poster.posted[0][2][0].context["form"]
        record = await store.get_form(token)
        assert record is not None and record.thread_root_id == "p1"  # so the submission resumes there
        server, spy = await _server(store, poster)
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(
                    f"http://127.0.0.1:{server.port}/dialog",
                    json={"type": "dialog_submission", "state": token, "cancelled": False, "user_id": "u",
                          "submission": {"summary": "crash", "details": "", "prio": "high", "urgent": True}},
                ) as resp:
                    assert resp.status == 200
            msg = spy.submitted[0]
            assert msg.conversation_id == "dm1" and msg.kind == KIND_DM and msg.ref.thread_root_id == "p1"
        finally:
            await server.stop()
    finally:
        await store.close()


# --- fields on a confirmation card (K187) --------------------------------------


def _deploy_form() -> Form:
    return Form(title="Deploy", fields=(
        FormField(name="env", label="Environment", type="select", choices=(
            Choice("Staging", "stg", "Built-in"), Choice("Production", "prod", "Custom"),
        )),
    ))


class WhisperingPoster(FakePoster):
    """Opens dialogs and says a word to one person in a conversation."""

    def __init__(self) -> None:
        super().__init__()
        self.whispers: list[tuple[ConversationRef, str, str]] = []

    async def whisper_notice(self, ref, user_id, text, *, code="", link="", label="") -> None:
        self.whispers.append((ref, user_id, text))


async def _card_server(store, poster, approvals: PendingApprovals) -> InteractionsServer:
    dispatcher = InteractionDispatcher(store, presence_of(poster), PendingUiRequests(), store, approvals=approvals)
    server = InteractionsServer(
        dispatcher, MattermostCallbackCodec(), presence_of(poster),
        host="127.0.0.1", port=0, dialog_submit_url="http://x/dialog",
    )
    await server.start()
    return server


def _register_card(approvals: PendingApprovals, token: str = "tok-1") -> list[dict]:
    """A card about a deploy with one field, answerable by u9; what each change told the card."""
    told: list[dict] = []
    approvals.register(
        token, kind="tool", principal="assistant", scopes=("deploy",), approvers=frozenset({"u9"}),
        form=_deploy_form(), answers={"env": "stg"}, on_answers=lambda a: told.append(dict(a)),
    )
    return told


async def _post_json(port: int, path: str, body: dict) -> dict:
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port}{path}", json=body) as resp:
            assert resp.status == 200
            return await resp.json()


def _change(token: str = "tok-1", user_id: str = "u9", **context) -> dict:
    return {"user_id": user_id, "channel_id": "C9", "trigger_id": "trg-1",
            "context": {APPROVAL_KEY: token, "value": CHANGE_INPUTS_VALUE, **context}}


def _card_dialog(card: CardFormState, submission: dict, *, user_id: str = "u9", cancelled: bool = False) -> dict:
    return {"type": "dialog_submission", "state": card.encode(), "cancelled": cancelled,
            "user_id": user_id, "submission": submission}


async def test_the_change_button_opens_the_cards_fields_as_a_dialog_and_answers_nothing(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster, approvals = WhisperingPoster(), PendingApprovals()
    server = await _card_server(store, poster, approvals)
    try:
        _register_card(approvals)
        assert await _post_json(server.port, "/interact", _change()) == {}  # no message change; the dialog is up
        [(trigger, form, submit_url, state)] = poster.dialogs
        assert (trigger, submit_url) == ("trg-1", "http://x/dialog")
        assert form.fields[0].name == "env" and form.fields[0].value == "stg"  # what is chosen now
        assert CardFormState.decode(state) == CardFormState("tok-1", "assistant", whispered=False, channel_id="C9")
        assert approvals.pending("tok-1")  # nothing decided
        # A whispered card's dialog remembers it, for telling the person what they chose.
        assert await _post_json(server.port, "/interact", _change(**{WHISPERED_KEY: "1"})) == {}
        card = CardFormState.decode(poster.dialogs[-1][3])
        assert card is not None and card.whispered is True
    finally:
        await server.stop()
        await store.close()


async def test_a_change_with_nothing_to_change_is_said_to_the_clicker(tmp_path: Path) -> None:
    """A card nobody waits on any more, and one the clicker may not answer:
    no dialog, a line they alone see."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster, approvals = WhisperingPoster(), PendingApprovals()
    server = await _card_server(store, poster, approvals)
    try:
        _register_card(approvals)
        gone = {"ephemeral_text": CARD_INPUTS_GONE_TEXT}
        assert await _post_json(server.port, "/interact", _change("long-gone")) == gone
        assert await _post_json(server.port, "/interact", _change(user_id="u8")) == gone
        assert poster.dialogs == []
    finally:
        await server.stop()
        await store.close()


async def test_a_submitted_card_dialog_changes_the_answers_and_tells_a_whispered_cards_reader(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster, approvals = WhisperingPoster(), PendingApprovals()
    server = await _card_server(store, poster, approvals)
    try:
        told = _register_card(approvals)
        card = CardFormState("tok-1", "assistant", whispered=True, channel_id="C9")
        assert await _post_json(server.port, "/dialog", _card_dialog(card, {"env": "prod"})) == {}
        assert told == [{"env": "prod"}]
        form = approvals.form_of("tok-1")
        assert form is not None and form.fields[0].value == "prod" and approvals.pending("tok-1")
        [(ref, user, text)] = poster.whispers
        assert (ref.channel_id, user) == ("C9", "u9")
        assert text == answers_said(form, ["env"]) and "prod" in text.lower()  # the card as it now holds the answer
        assert poster.retracted == []  # nothing an application's form would strike off
    finally:
        await server.stop()
        await store.close()


async def test_a_submitted_card_dialog_of_a_card_in_the_open_leaves_the_telling_to_the_card(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster, approvals = WhisperingPoster(), PendingApprovals()
    server = await _card_server(store, poster, approvals)
    try:
        told = _register_card(approvals)
        card = CardFormState("tok-1", "assistant", channel_id="C9")
        assert await _post_json(server.port, "/dialog", _card_dialog(card, {"env": "prod"})) == {}
        assert told == [{"env": "prod"}] and poster.whispers == []
    finally:
        await server.stop()
        await store.close()


async def test_an_answer_the_card_does_not_take_keeps_the_dialog_open_saying_why(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster, approvals = WhisperingPoster(), PendingApprovals()
    server = await _card_server(store, poster, approvals)
    try:
        told = _register_card(approvals)
        card = CardFormState("tok-1", "assistant", whispered=True, channel_id="C9")
        answer = await _post_json(server.port, "/dialog", _card_dialog(card, {"env": "nope"}))
        assert answer == {"error": CARD_INPUTS_INVALID_TEXT}
        form = approvals.form_of("tok-1")
        assert told == [] and form is not None and form.fields[0].value == "stg" and poster.whispers == []
    finally:
        await server.stop()
        await store.close()


async def test_a_cancelled_card_dialog_changes_nothing(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster, approvals = WhisperingPoster(), PendingApprovals()
    server = await _card_server(store, poster, approvals)
    try:
        told = _register_card(approvals)
        card = CardFormState("tok-1", "assistant", whispered=True, channel_id="C9")
        assert await _post_json(server.port, "/dialog", _card_dialog(card, {}, cancelled=True)) == {}
        form = approvals.form_of("tok-1")
        assert told == [] and form is not None and form.fields[0].value == "stg"
        assert poster.whispers == [] and approvals.pending("tok-1")
    finally:
        await server.stop()
        await store.close()


async def test_a_card_dialog_submitted_after_the_card_was_answered_says_so(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster, approvals = WhisperingPoster(), PendingApprovals()
    server = await _card_server(store, poster, approvals)
    try:
        card = CardFormState("gone-tok", "assistant", channel_id="C9")
        assert await _post_json(server.port, "/dialog", _card_dialog(card, {"env": "prod"})) == {}
        assert [(ref.channel_id, user, text) for ref, user, text in poster.whispers] == [("C9", "u9", CARD_INPUTS_GONE_TEXT)]
    finally:
        await server.stop()
        await store.close()


async def test_a_ticked_box_on_a_whispered_card_is_told_back_as_yes(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster, approvals = WhisperingPoster(), PendingApprovals()
    server = await _card_server(store, poster, approvals)
    try:
        approvals.register(
            "tok-1", kind="tool", principal="assistant", scopes=("deploy",), approvers=frozenset({"u9"}),
            form=Form(title="Deploy", fields=(FormField(name="force", label="Force", type="bool", optional=True),)),
            answers={"force": "false"},
        )
        card = CardFormState("tok-1", "assistant", whispered=True, channel_id="C9")
        assert await _post_json(server.port, "/dialog", _card_dialog(card, {"force": True})) == {}
        form = approvals.form_of("tok-1")
        assert form is not None and form.fields[0].value == "true"  # the answer itself was taken
        [(_, _, text)] = poster.whispers
        assert "Force: yes" in text
    finally:
        await server.stop()
        await store.close()
