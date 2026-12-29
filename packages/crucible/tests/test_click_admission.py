# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Every click passes the turn admission (``ports.admission``): a click on a
request for authorization, on a question the turn waits on, on a widget, a
form or a screen is asked of the same rule a message is, for the agent whose
card it is. A click that is not admitted does nothing — the card stays live
for after the sign-in — and the person is told privately, with the link: in
the click's ephemeral answer on Mattermost, in a whisper on Slack, in the
hub's refusal on http. Without an admission every click goes through as it
always did."""

import asyncio
from pathlib import Path

import aiohttp
from slack_bolt.async_app import AsyncApp

from crucible.approvals import (
    ANSWER_ONCE,
    APPROVAL_KEY,
    ApprovalOutcome,
    PendingApprovals,
)
from crucible.budget import BudgetAdmission
from crucible.config import IntegrationsSettings
from crucible.gateways.http import (
    HttpChatClient,
    HttpHub,
    HubForwarder,
    InternalRoutes,
    TokenCallers,
)
from crucible.gateways.mattermost import MattermostCallbackCodec
from crucible.gateways.slack.interactions import SlackInteractions
from crucible.gateways.slack.rendering import FORM_CALLBACK, build_action_blocks
from crucible.interactions import (
    AgentSink,
    InteractionDispatcher,
    InteractionsServer,
    MappingPresence,
)
from crucible.interactions.pending_ui import CONFIRM_YES, PendingUiRequests
from crucible.interactions.screens import (
    ScreenRegistry,
    ScreenState,
    View,
    screen_action,
)
from crucible.interactions.wiring import InteractionWiring
from crucible.ports.admission import (
    CLICK_ACTION_ATTRIBUTE,
    CLICK_APPROVAL,
    CLICK_FORM,
    CLICK_KIND_ATTRIBUTE,
    CLICK_PENDING,
    CLICK_SCREEN,
    CLICK_WIDGET,
    NOTICE_NOT_ADMITTED,
    ClickNotAdmitted,
    ClickOrigin,
    NotAdmitted,
    click_message,
)
from crucible.ports.agent.spec import Budget
from crucible.ports.chat.flow import TurnOutcome
from crucible.ports.chat.interactions import form_to_json
from crucible.ports.chat.types import (
    KIND_THREAD,
    Action,
    ApprovalCard,
    ConversationRef,
    Form,
    FormField,
    IncomingMessage,
)
from crucible.ports.replica import Replica
from crucible.store.base import FormRecord, InteractionRecord, Store, UsageRecord
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.chat import FakeChat
from crucible.testing.servers import free_port
from tests.test_http_hub import FakeDirectory, FakeSink

AGENT = "assistant"
LATE = "uid-late"  # a person whose sign-in has expired
TEXT = "Sign in again to go on."
LINK = "https://sso.example/start"
WAIT = 2.0  # every wait is bounded: a lost answer fails rather than hangs


class Rule:
    """The application's rule: refuses the people in ``refused``, writes down
    every question."""

    def __init__(self, *refused: str) -> None:
        self.refused = set(refused)
        self.asked: list[tuple[str, IncomingMessage]] = []

    async def admit(self, agent: str, msg: IncomingMessage) -> NotAdmitted | None:
        self.asked.append((agent, msg))
        if msg.user_id in self.refused:
            return NotAdmitted(TEXT, link=LINK, label="Sign in")
        return None

    def last(self) -> tuple[str, IncomingMessage]:
        return self.asked[-1]


class WhisperingChat(FakeChat):
    """A chat client that can speak to one person in a conversation."""

    def __init__(self) -> None:
        super().__init__()
        self.whispers: list[tuple[ConversationRef, str, str, str, str]] = []  # (ref, user, text, code, link)

    async def whisper_notice(self, ref, user_id, text, *, code="", link="", label="") -> None:
        self.whispers.append((ref, user_id, text, code, link))


class SinkSpy:
    def __init__(self) -> None:
        self.submitted: list[IncomingMessage] = []

    def submit(self, msg, chat) -> None:
        self.submitted.append(msg)


class DemoScreen:
    command = "demo"

    async def render(self, state: ScreenState, *, user_id: str) -> View:
        return View.of("demo", (screen_action(state.with_data(page=1), id="next", label="Next"),))


def _form() -> Form:
    return Form(title="Bug report", fields=(FormField(name="summary", label="Summary", type="text"),))


def _widget(token: str = "wtok") -> InteractionRecord:
    return InteractionRecord(
        interaction_id="i1", token=token, agent=AGENT, channel_id="ch1", conversation_id="root1",
        kind=KIND_THREAD, created_at="2026-12-12T00:00:00+00:00", gateway="mattermost",
    )


def _form_record(token: str = "ftok") -> FormRecord:
    return FormRecord(
        token=token, agent=AGENT, channel_id="ch1", conversation_id="root1", kind=KIND_THREAD,
        spec=form_to_json(_form()), created_at="2026-12-12T00:00:00+00:00", gateway="mattermost",
    )


class Engine:
    """One dispatcher over a real store, the pending registries and a screen,
    with the rule as its admission (None: no admission)."""

    def __init__(self, store: SqlStore, rule: Rule | None, **kw) -> None:
        self.store = store
        self.chat = WhisperingChat()
        self.spy = SinkSpy()
        self.approvals = PendingApprovals()
        self.pending = PendingUiRequests()
        screens = ScreenRegistry()
        screens.register(DemoScreen())
        self.presence = MappingPresence({AGENT: AgentSink(sink=self.spy, gateways={"mattermost": self.chat}, default="mattermost")})
        self.dispatcher = InteractionDispatcher(
            store, self.presence, self.pending, store,
            approvals=self.approvals, screens=screens, callback_url="http://x/interact", admission=rule, **kw,
        )

    def ask_approval(self, token: str = "atok"):
        return self.approvals.register(token, kind="tool", principal=AGENT, scopes=("dangerous",))

    def ask_pending(self, token: str = "ptok"):
        return self.pending.register(token, method="confirm", agent=AGENT, conversation_id="root1")


def _kind_and_action(msg: IncomingMessage) -> tuple[str, str]:
    assert msg.turn is not None
    return msg.turn.attributes[CLICK_KIND_ATTRIBUTE], msg.turn.attributes[CLICK_ACTION_ATTRIBUTE]


# -- the message a click is asked about ----------------------------------------


def test_a_click_is_asked_about_as_the_clickers_synthetic_message_with_its_kind_and_control() -> None:
    origin = ClickOrigin(user_id="u1", gateway="slack", username="ann", channel_id="C1", thread_root_id="9.1", action_id="deny")
    msg = click_message(CLICK_APPROVAL, origin, text="deny")
    assert (msg.user_id, msg.username, msg.gateway, msg.text) == ("u1", "ann", "slack", "deny")
    assert msg.synthetic and not msg.engine_started
    assert (msg.channel_id, msg.conversation_id, msg.ref.thread_root_id, msg.kind) == ("C1", "9.1", "9.1", KIND_THREAD)
    assert _kind_and_action(msg) == (CLICK_APPROVAL, "deny")
    assert msg.click is not None and msg.click.action_id == "deny"
    assert msg.turn is not None and msg.turn.turn_id == ""  # it opens no turn
    known = ConversationRef("D1", "D1", "m", "")
    assert click_message(CLICK_FORM, origin, ref=known, conversation_kind="dm").kind == "dm"


# -- the dispatcher ------------------------------------------------------------


async def test_without_an_admission_every_click_goes_through_as_before(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    engine = Engine(store, None)
    try:
        future = engine.ask_approval()
        origin = ClickOrigin(user_id=LATE, gateway="mattermost")
        assert await engine.dispatcher.resolve_approval("atok", ANSWER_ONCE, LATE, origin=origin) is ApprovalOutcome.RESOLVED
        assert (await asyncio.wait_for(future, WAIT)).allowed
        await store.create_interaction(_widget())
        await engine.dispatcher.consume_action("wtok", "Yes", LATE, origin=origin)
        assert [m.text for m in engine.spy.submitted] == ["Yes"]
    finally:
        await store.close()


async def test_a_click_from_somebody_the_request_is_not_addressed_to_is_not_asked_about(tmp_path: Path) -> None:
    """Who may answer comes first: signing in would not make a stranger an approver."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule(LATE)
    engine = Engine(store, rule)
    try:
        engine.approvals.register("atok", kind="tool", principal=AGENT, scopes=("x",), approvers=frozenset({"uid-owner"}))
        assert await engine.dispatcher.resolve_approval(
            "atok", ANSWER_ONCE, LATE, origin=ClickOrigin(user_id=LATE),
        ) is ApprovalOutcome.NOT_ALLOWED
        assert rule.asked == []
    finally:
        await store.close()


async def test_the_stop_word_is_not_asked_about(tmp_path: Path) -> None:
    """Stopping starts nothing: a person who may not have a turn may end one."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule(LATE)
    engine = Engine(store, rule, stop_command="stop")
    try:
        opened = await engine.dispatcher.open_screen(
            AGENT, "/stop", channel_id="ch1", conversation_id="ch1", kind="channel", user_id=LATE, gateway="mattermost",
        )
        assert opened.owned and rule.asked == []
    finally:
        await store.close()


async def test_the_budget_holds_the_clicks_that_start_a_turn_and_lets_the_rest_through(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        await store.add_usage(UsageRecord(agent=AGENT, user_id="u1", at="2999-01-01T00:00:00+00:00", total=10))
        rule = BudgetAdmission(store, lambda _agent: Budget(tokens_per_day=1))
        origin = ClickOrigin(user_id="u1", gateway="slack")
        for kind in (CLICK_APPROVAL, CLICK_PENDING, CLICK_SCREEN):
            assert await rule.admit(AGENT, click_message(kind, origin)) is None, kind
        for kind in (CLICK_WIDGET, CLICK_FORM):
            assert await rule.admit(AGENT, click_message(kind, origin)) is not None, kind
    finally:
        await store.close()


# -- Mattermost: the callback receiver -----------------------------------------


async def _receiver(engine: Engine) -> tuple[InteractionsServer, int]:
    port = free_port()
    server = InteractionsServer(
        engine.dispatcher, MattermostCallbackCodec(), engine.presence, host="127.0.0.1", port=port,
        dialog_submit_url="http://x/dialog", command_tokens=lambda _agent: ("ctok",),
    )
    await server.start()
    return server, port


async def _mm_post(port: int, path: str, body: dict, *, form: bool = False) -> dict:
    async with aiohttp.ClientSession() as s:
        url = f"http://127.0.0.1:{port}{path}"
        async with (s.post(url, data=body) if form else s.post(url, json=body)) as response:
            assert response.status == 200
            return await response.json()


def _mm_click(user_id: str, context: dict, **extra) -> dict:
    return {"user_id": user_id, "user_name": "late", "channel_id": "ch1", "post_id": "p1", "context": context, **extra}


REFUSED_EPHEMERAL = {"ephemeral_text": f"{TEXT}\n\n[Sign in]({LINK})"}


async def test_mattermost_an_approval_click_not_admitted_is_told_privately_and_the_request_waits(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule(LATE)
    engine = Engine(store, rule)
    server, port = await _receiver(engine)
    try:
        future = engine.ask_approval()
        click = _mm_click(LATE, {APPROVAL_KEY: "atok", "value": ANSWER_ONCE, "id": "once"})
        assert await _mm_post(port, "/interact", click) == REFUSED_EPHEMERAL
        assert not future.done() and engine.approvals.pending("atok")
        agent, msg = rule.last()
        assert agent == AGENT and msg.user_id == LATE and msg.username == "late" and msg.channel_id == "ch1"
        assert msg.synthetic and msg.gateway == "mattermost"
        assert _kind_and_action(msg) == (CLICK_APPROVAL, "once")
        # Signed in again: the same card answers.
        rule.refused.clear()
        assert await _mm_post(port, "/interact", click) == {}
        assert (await asyncio.wait_for(future, WAIT)).allowed
    finally:
        await server.stop()
        await store.close()


async def test_mattermost_an_answer_to_a_waiting_question_not_admitted_leaves_it_waiting(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule(LATE)
    engine = Engine(store, rule)
    server, port = await _receiver(engine)
    try:
        future = engine.ask_pending()
        click = _mm_click(LATE, {"token": "ptok", "value": CONFIRM_YES, "label": "Allow", "id": "yes"})
        assert await _mm_post(port, "/interact", click) == REFUSED_EPHEMERAL
        assert not future.done()
        assert rule.last()[0] == AGENT and _kind_and_action(rule.last()[1]) == (CLICK_PENDING, "yes")
        rule.refused.clear()
        answer = await _mm_post(port, "/interact", click)
        assert answer["update"]["message"] == "Selected: Allow"
        assert (await asyncio.wait_for(future, WAIT)).confirmed
    finally:
        await server.stop()
        await store.close()


async def test_mattermost_a_widget_click_not_admitted_consumes_nothing(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule(LATE)
    engine = Engine(store, rule)
    server, port = await _receiver(engine)
    try:
        await store.create_interaction(_widget())
        click = _mm_click(LATE, {"token": "wtok", "value": "Yes", "id": "pick-yes", "data": "app-data"})
        assert await _mm_post(port, "/interact", click) == REFUSED_EPHEMERAL
        assert engine.spy.submitted == [] and await store.get_interaction("wtok") is not None
        agent, msg = rule.last()
        assert agent == AGENT and _kind_and_action(msg) == (CLICK_WIDGET, "pick-yes")
        assert msg.conversation_id == "root1" and msg.click is not None and msg.click.data == "app-data"
        rule.refused.clear()
        answer = await _mm_post(port, "/interact", click)
        assert "update" in answer
        assert [m.text for m in engine.spy.submitted] == ["Yes"]
        assert await store.get_interaction("wtok") is None
    finally:
        await server.stop()
        await store.close()


async def test_mattermost_a_form_not_admitted_neither_opens_nor_is_taken(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule(LATE)
    engine = Engine(store, rule)
    server, port = await _receiver(engine)
    try:
        await store.create_form(_form_record())
        click = _mm_click(LATE, {"form": "ftok", "id": "fill"}, trigger_id="trg")
        assert await _mm_post(port, "/interact", click) == REFUSED_EPHEMERAL
        assert engine.chat.dialogs == []
        assert _kind_and_action(rule.last()[1]) == (CLICK_FORM, "fill")
        # A submission from a dialog opened before the sign-in ran out: told
        # where the form is, alone; the form stays pending.
        submit = {"user_id": LATE, "state": "ftok", "submission": {"summary": "broken"}}
        assert await _mm_post(port, "/dialog", submit) == {}
        [(ref, user, text, code, link)] = engine.chat.whispers
        assert (ref.channel_id, ref.thread_root_id, user, text, code, link) == ("ch1", "root1", LATE, TEXT, NOTICE_NOT_ADMITTED, LINK)
        assert await store.get_form("ftok") is not None and engine.spy.submitted == []
        rule.refused.clear()
        assert await _mm_post(port, "/interact", click) == {}
        assert len(engine.chat.dialogs) == 1
        assert await _mm_post(port, "/dialog", submit) == {}
        assert await store.get_form("ftok") is None and len(engine.spy.submitted) == 1
    finally:
        await server.stop()
        await store.close()


async def test_mattermost_a_screen_not_admitted_is_neither_drawn_nor_redrawn(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule(LATE)
    engine = Engine(store, rule)
    server, port = await _receiver(engine)
    try:
        command = {"command": "/demo", "text": "", "channel_id": "ch1", "user_id": LATE, "user_name": "late", "token": "ctok"}
        answer = await _mm_post(port, f"/command/{AGENT}", command, form=True)
        assert answer == {"response_type": "ephemeral", "text": f"{TEXT}\n\n[Sign in]({LINK})"}
        assert engine.chat.posted_cards == []
        assert _kind_and_action(rule.last()[1]) == (CLICK_SCREEN, "")
        state = ScreenState(screen="demo", agent=AGENT)
        click = _mm_click(LATE, {"screen": "demo", "state": state.encode(), "id": "next"})
        assert await _mm_post(port, "/interact", click) == REFUSED_EPHEMERAL
        assert engine.chat.updated == []
        assert _kind_and_action(rule.last()[1]) == (CLICK_SCREEN, "next")
        rule.refused.clear()
        await _mm_post(port, f"/command/{AGENT}", command, form=True)
        assert len(engine.chat.posted_cards) == 1
        assert await _mm_post(port, "/interact", click) == {}
        assert len(engine.chat.updated) == 1
    finally:
        await server.stop()
        await store.close()


# -- Slack ---------------------------------------------------------------------


def _slack(engine: Engine) -> tuple[SlackInteractions, list[dict]]:
    app = AsyncApp(token="xoxb-fake", signing_secret="x" * 16)
    it = SlackInteractions(app, engine.dispatcher, engine.chat, agent=AGENT)  # type: ignore[arg-type]
    updates: list[dict] = []

    async def _record(**kwargs):
        updates.append(kwargs)
        return {"ok": True}

    app.client.chat_update = _record  # type: ignore[method-assign]
    app.client.chat_postEphemeral = _record  # type: ignore[method-assign]
    return it, updates


def _slack_click(user_id: str, action: Action) -> dict:
    element = build_action_blocks("q", [action])[-1]["elements"][0]
    return {
        "user": {"id": user_id, "username": "late"}, "channel": {"id": "C1"},
        "message": {"ts": "1.2", "thread_ts": "1.1"}, "trigger_id": "trg", "actions": [element],
    }


def _whispered(engine: Engine) -> tuple[str, str, str, str, str]:
    ref, user, text, code, link = engine.chat.whispers[-1]
    return ref.channel_id, ref.thread_root_id, user, text, link


async def test_slack_every_kind_of_click_not_admitted_is_whispered_and_leaves_its_card_live(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule(LATE)
    engine = Engine(store, rule)
    it, updates = _slack(engine)
    try:
        approval = engine.ask_approval()
        question = engine.ask_pending()
        await store.create_interaction(_widget())
        await store.create_form(_form_record())
        state = ScreenState(screen="demo", agent=AGENT)
        clicks = {
            CLICK_APPROVAL: Action(id="once", label="Allow once", value=ANSWER_ONCE, context={APPROVAL_KEY: "atok"}),
            CLICK_PENDING: Action(id="yes", label="Allow", value=CONFIRM_YES, context={"token": "ptok"}),
            CLICK_WIDGET: Action(id="pick-yes", label="Yes", value="Yes", context={"token": "wtok"}),
            CLICK_FORM: Action(id="fill", label="Fill in", value="", context={"form": "ftok"}),
            CLICK_SCREEN: screen_action(state, id="next", label="Next"),
        }
        for kind, action in clicks.items():
            await it.handle_action(_slack_click(LATE, action))
            # Told in the thread the card is in, with the link.
            assert _whispered(engine) == ("C1", "1.1", LATE, TEXT, LINK), kind
            assert _kind_and_action(rule.last()[1]) == (kind, action.id), kind
            assert rule.last()[0] == AGENT and rule.last()[1].gateway == "slack"
        assert len(engine.chat.whispers) == len(clicks)
        assert updates == []  # no buttons stripped, nothing redrawn
        assert not approval.done() and not question.done()
        assert await store.get_interaction("wtok") is not None and await store.get_form("ftok") is not None
        assert engine.chat.dialogs == [] and engine.chat.updated == [] and engine.spy.submitted == []
        # A submission from a modal opened before the sign-in ran out: told at
        # the form's own conversation; the form stays pending.
        view = {"user": {"id": LATE}, "view": {"callback_id": FORM_CALLBACK, "private_metadata": "ftok", "state": {"values": {}}}}
        await it.handle_view(view)
        assert _whispered(engine) == ("ch1", "root1", LATE, TEXT, LINK)
        assert await store.get_form("ftok") is not None
        # A screen's slash command, the same.
        await it.handle_command({"command": "/demo", "channel_id": "C2", "user_id": LATE}, respond=_never)
        assert _whispered(engine)[:3] == ("C2", "", LATE) and engine.chat.posted_cards == []

        # Signed in again: every card answers.
        rule.refused.clear()
        for action in clicks.values():
            await it.handle_action(_slack_click(LATE, action))
        assert (await asyncio.wait_for(approval, WAIT)).allowed
        assert (await asyncio.wait_for(question, WAIT)).confirmed
        assert [m.text for m in engine.spy.submitted] == ["Yes"]
        assert len(engine.chat.dialogs) == 1 and len(engine.chat.updated) == 1
        await it.handle_view(view)
        assert await store.get_form("ftok") is None and len(engine.spy.submitted) == 2
    finally:
        if it._app.client.session is not None:
            await it._app.client.session.close()
        await store.close()


async def _never(text: str) -> None:
    raise AssertionError(f"a refused command is whispered, not answered: {text!r}")


# -- http ----------------------------------------------------------------------


async def test_http_a_click_not_admitted_is_refused_in_the_hubs_shape_and_the_card_stays(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule("u-7")
    approvals = PendingApprovals()
    dispatcher = InteractionDispatcher(store, MappingPresence({}), PendingUiRequests(), store, approvals=approvals, admission=rule)
    future = approvals.register("ap-1", kind="tool", principal="helper", scopes=("dangerous",))
    done = asyncio.Event()

    async def asks(msg, chat):
        await chat.post_actions(
            msg.ref, "Allow?", [Action(id="once", label="Allow once", value=ANSWER_ONCE, context={APPROVAL_KEY: "ap-1"})],
            callback_url="",
        )
        await asyncio.wait_for(done.wait(), WAIT)
        return TurnOutcome.ACTED

    port = free_port()
    sink = FakeSink(asks)
    hub = HttpHub("127.0.0.1", port, TokenCallers({"portal": ("tok-portal", None)}), directory=FakeDirectory(),
                  max_wait_s=0.2, dispatcher=dispatcher)
    hub.register_agent("helper", sink, HttpChatClient(hub.turns, "helper"))
    auth = {"Authorization": "Bearer tok-portal", "X-User-Id": "u-7", "X-Username": "alice"}
    await hub.start()
    try:
        async with aiohttp.ClientSession() as s:
            base = f"http://127.0.0.1:{port}"
            async with s.post(f"{base}/v1/agents/helper/conversations/c1/messages",
                              json={"clientMessageId": "m1", "text": "go"}, headers=auth) as r:
                turn_id = (await r.json())["turnId"]
            async with s.get(f"{base}/v1/turns/{turn_id}/events?after=1&wait=0.5", headers=auth) as r:
                post_id = (await r.json())["events"][0]["postId"]
            answer = {"postId": post_id, "actionId": "once"}
            async with s.post(f"{base}/v1/turns/{turn_id}/actions", json=answer, headers=auth) as r:
                assert r.status == 403
                assert await r.json() == {
                    "error": {"code": NOTICE_NOT_ADMITTED, "message": TEXT}, "link": LINK, "label": "Sign in",
                }
            assert not future.done()
            agent, msg = rule.last()
            assert agent == "helper" and msg.username == "alice" and msg.gateway == "http"
            assert msg.channel_id == "portal:c1" and _kind_and_action(msg) == (CLICK_APPROVAL, "once")
            rule.refused.clear()
            async with s.post(f"{base}/v1/turns/{turn_id}/actions", json=answer, headers=auth) as r:
                assert r.status == 200 and await r.json() == {"outcome": "resolved"}
            assert (await asyncio.wait_for(future, WAIT)).allowed
            done.set()
    finally:
        done.set()
        await hub.stop()
        await store.close()


# -- a click on another replica's question --------------------------------------


class _Replicas:
    def __init__(self, urls: dict[str, str]) -> None:
        self.urls = urls

    async def claim_conversation(self, agent, conversation, replica, *, take=False):
        raise AssertionError("not asked by a click")

    async def replica_url(self, replica):
        return self.urls.get(replica)


async def test_a_forwarded_click_is_judged_where_its_question_is_and_told_where_it_came_in(tmp_path: Path) -> None:
    """The question waits on replica a1, which knows the agent; the click came
    in through b2's receiver. a1 asks its admission with the click as b2 saw
    it, and b2 tells the person through its own gateway."""
    holder_store = SqlStore(sqlite_url(tmp_path / "a1.sqlite"))
    receiver_store = SqlStore(sqlite_url(tmp_path / "b2.sqlite"))
    rule = Rule(LATE)
    holder = Engine(holder_store, rule, replica=Replica("a1"))
    hub_port = free_port()
    internal = InternalRoutes("shared", holder.presence, dispatcher=holder.dispatcher)
    hub = HttpHub("127.0.0.1", hub_port, TokenCallers({}), directory=FakeDirectory(), max_wait_s=0.2, routes=internal.routes)
    forwarder = HubForwarder("shared")
    # The receiving replica asks nobody itself: no admission of its own.
    receiving = Engine(
        receiver_store, None,
        replica=Replica("b2"), replicas=_Replicas({"a1": f"http://127.0.0.1:{hub_port}"}), clicks=forwarder,
    )
    await hub.start()
    server, port = await _receiver(receiving)
    try:
        future = holder.ask_approval("a1.atok")
        click = _mm_click(LATE, {APPROVAL_KEY: "a1.atok", "value": ANSWER_ONCE, "id": "once"})
        assert await _mm_post(port, "/interact", click) == REFUSED_EPHEMERAL
        assert not future.done() and holder.approvals.pending("a1.atok")
        agent, msg = rule.last()
        assert agent == AGENT and msg.user_id == LATE and msg.username == "late" and msg.channel_id == "ch1"
        assert msg.gateway == "mattermost" and _kind_and_action(msg) == (CLICK_APPROVAL, "once")
        question = holder.ask_pending("a1.ptok")
        pending_click = _mm_click(LATE, {"token": "a1.ptok", "value": CONFIRM_YES, "id": "yes"})
        assert await _mm_post(port, "/interact", pending_click) == REFUSED_EPHEMERAL
        assert not question.done() and _kind_and_action(rule.last()[1]) == (CLICK_PENDING, "yes")
        rule.refused.clear()
        assert await _mm_post(port, "/interact", click) == {}
        assert (await asyncio.wait_for(future, WAIT)).allowed
        assert "update" in await _mm_post(port, "/interact", pending_click)
        assert (await asyncio.wait_for(question, WAIT)).confirmed
    finally:
        await server.stop()
        await forwarder.aclose()
        await hub.stop()
        await holder_store.close()
        await receiver_store.close()


async def test_a_click_not_admitted_raises_with_the_verdict_and_where_to_tell(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    engine = Engine(store, Rule(LATE))
    try:
        await store.create_interaction(_widget())
        try:
            await engine.dispatcher.consume_action("wtok", "Yes", LATE, origin=ClickOrigin(user_id=LATE))
        except ClickNotAdmitted as refused:
            assert refused.verdict.link == LINK and refused.agent == AGENT
            assert refused.ref is not None and refused.ref.thread_root_id == "root1"
        else:
            raise AssertionError("the click was admitted")
    finally:
        await store.close()


async def test_the_wiring_hands_the_admission_to_the_dispatcher(tmp_path: Path) -> None:
    """An application passes its rule to the interactivity it composes, as it
    passes it to its flows."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    approvals = PendingApprovals()
    settings = IntegrationsSettings(enabled=True, host="127.0.0.1", port=0, public_url="http://x", ui_timeout=1.0)
    wiring = InteractionWiring(
        settings, store, MappingPresence({}), codec=MattermostCallbackCodec(), needs_receiver=False,
        approvals=approvals, admission=Rule(LATE),
    )
    try:
        assert wiring.dispatcher is not None
        approvals.register("atok", kind="tool", principal=AGENT, scopes=("x",))
        try:
            await wiring.dispatcher.resolve_approval("atok", ANSWER_ONCE, LATE, origin=ClickOrigin(user_id=LATE))
        except ClickNotAdmitted:
            pass
        else:
            raise AssertionError("the click was admitted")
        assert approvals.pending("atok")
    finally:
        await store.close()


async def test_http_a_card_the_conversation_holds_is_refused_the_same_way(tmp_path: Path) -> None:
    """A confirmation raised on another gateway, answered by the conversation."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    rule = Rule("u-7")
    approvals = PendingApprovals()
    dispatcher = InteractionDispatcher(store, MappingPresence({}), PendingUiRequests(), store, approvals=approvals, admission=rule)
    future = approvals.register("ap-1", kind="tool", principal="helper", scopes=("dangerous",))
    port = free_port()
    hub = HttpHub("127.0.0.1", port, TokenCallers({"portal": ("tok-portal", None)}), directory=FakeDirectory(),
                  max_wait_s=0.2, dispatcher=dispatcher)
    hub.register_agent("helper", FakeSink(), HttpChatClient(hub.turns, "helper"))
    chat = HttpChatClient(hub.turns, "helper")
    ref = ConversationRef(channel_id="portal:u-7", conversation_id="portal:c1", message_id="", thread_root_id="")
    card = ApprovalCard(agent="helper", headline="wants to run dangerous", tool="dangerous", expires_at="2999-01-01T00:00:00+00:00")
    allow = Action(id="yes", label="Allow", value=ANSWER_ONCE, context={APPROVAL_KEY: "ap-1"})
    auth = {"Authorization": "Bearer tok-portal", "X-User-Id": "u-7"}
    await hub.start()
    try:
        post_id = await chat.post_confirmation(ref, card, [allow], callback_url="")
        url = f"http://127.0.0.1:{port}/v1/agents/helper/conversations/c1/actions"
        async with aiohttp.ClientSession() as s:
            async with s.post(url, json={"postId": post_id, "actionId": "yes"}, headers=auth) as r:
                assert r.status == 403
                assert (await r.json())["error"] == {"code": NOTICE_NOT_ADMITTED, "message": TEXT}
            assert not future.done() and _kind_and_action(rule.last()[1]) == (CLICK_APPROVAL, "yes")
            rule.refused.clear()
            async with s.post(url, json={"postId": post_id, "actionId": "yes"}, headers=auth) as r:
                assert r.status == 200 and await r.json() == {"outcome": "resolved"}
        assert (await asyncio.wait_for(future, WAIT)).allowed
    finally:
        await hub.stop()
        await store.close()


async def test_an_interaction_is_read_without_being_taken_on_every_backend(store: Store) -> None:
    await store.create_interaction(_widget())
    assert await store.get_interaction("wtok") == _widget()
    assert await store.get_interaction("wtok") is not None  # still there
    assert await store.take_interaction("wtok") == _widget()
    assert await store.get_interaction("wtok") is None
    assert await store.get_interaction("never") is None
