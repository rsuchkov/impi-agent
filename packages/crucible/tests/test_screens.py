# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Engine screens: a command the engine answers itself, and clicks that redraw
the same message instead of starting a turn."""

from pathlib import Path

import pytest

from crucible.interactions import InteractionDispatcher
from crucible.interactions.pending_ui import PendingUiRequests
from crucible.interactions.screens import (
    ScreenRegistry,
    ScreenState,
    View,
    screen_action,
    state_from_context,
)
from crucible.ports.admission import ClickOrigin
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.chat import FakeChat
from crucible.testing.presence import presence_of


class SinkSpy:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit(self, msg, chat) -> None:
        self.submitted.append(msg)


class CountingScreen:
    command = "demo"

    def __init__(self) -> None:
        self.renders: list[ScreenState] = []

    async def render(self, state: ScreenState, *, user_id: str) -> View:
        self.renders.append(state)
        page = int(state.data.get("page") or 0)
        return View.of(
            f"page {page}",
            (screen_action(state.with_data(page=page + 1), id="next", label="Next"),),
        )


def _dispatcher(store, chat, spy, screens):
    return InteractionDispatcher(
        store, presence_of(chat, sink=spy), PendingUiRequests(), store,
        screens=screens, callback_url="http://x/interact",
    )


# --- the mechanism ---------------------------------------------------------------

def test_state_round_trips_through_an_action() -> None:
    state = ScreenState(screen="demo", agent="assistant", data={"page": 3})
    action = screen_action(state, id="next", label="Next")

    decoded = state_from_context(action.context)

    assert decoded == state
    assert state_from_context({"token": "t"}) is None  # a plain widget isn't a screen


async def test_a_command_with_a_screen_never_reaches_an_agent(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, spy = FakeChat(), SinkSpy()
    screens = ScreenRegistry()
    screens.register(CountingScreen())
    dispatcher = _dispatcher(store, chat, spy, screens)
    try:
        opened = await dispatcher.open_screen(
            "assistant", "/demo", channel_id="ch1", conversation_id="ch1",
            kind="channel", user_id="u1",
        )

        assert opened.owned is True and opened.answer == ""
        assert spy.submitted == []  # no turn: the engine answered
        ref, cards, _url = chat.posted_cards[0]
        assert cards[0].text == "page 0" and ref.channel_id == "ch1"
        assert cards[0].actions[0].context["screen"] == "demo"
    finally:
        await store.close()


async def test_an_unknown_command_is_left_to_the_agent(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    dispatcher = _dispatcher(store, FakeChat(), SinkSpy(), ScreenRegistry())
    try:
        opened = await dispatcher.open_screen(
            "assistant", "/summarize", channel_id="ch1", conversation_id="ch1",
            kind="channel", user_id="u1",
        )
        assert opened.owned is False
    finally:
        await store.close()


async def test_a_click_redraws_the_same_message(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, spy = FakeChat(), SinkSpy()
    screen = CountingScreen()
    screens = ScreenRegistry()
    screens.register(screen)
    dispatcher = _dispatcher(store, chat, spy, screens)
    try:
        await dispatcher.open_screen(
            "assistant", "demo", channel_id="ch1", conversation_id="ch1",
            kind="channel", user_id="u1",
        )
        state = chat.posted_cards[0][1][0].actions[0].context["state"]

        assert await dispatcher.redraw_screen(state, "", post_id="p1", user_id="u1", origin=ClickOrigin(user_id="u1")) is not None

        assert spy.submitted == []  # still no turn
        assert len(chat.posted_cards) == 1  # and no second message
        post_id, cards = chat.updated[0]
        assert (post_id, cards[0].text) == ("p1", "page 1")  # the state it carried
        assert cards[0].actions[0].context["screen"] == "demo"
    finally:
        await store.close()


async def test_a_click_with_unreadable_state_is_ignored(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    screens = ScreenRegistry()
    screens.register(CountingScreen())
    dispatcher = _dispatcher(store, chat, SinkSpy(), screens)
    try:
        assert await dispatcher.redraw_screen("not json", "", post_id="p1", user_id="u", origin=ClickOrigin(user_id="u")) is None
        assert chat.updated == []
    finally:
        await store.close()


# --- a turn can open one too -----------------------------------------------------

def _service(store, chat, screens):
    from crucible.interactions.service import InteractionService

    return InteractionService(
        presence_of(chat), store, store, store,
        callback_url="http://x/interact", screens=screens,
    )


async def _open_via_tool(store, chat, screens, name: str):
    from crucible.builtin_tools import OpenScreen
    from crucible.tools.base import ToolContext

    record, _ = await store.get_or_create("assistant", "ch1", "ch1", "channel", user_id="u1")
    ctx = ToolContext(
        agent_name="assistant", directory=None,  # type: ignore[arg-type]  # unused here
        runtime_session_id=record.runtime_session_id,
        interaction_svc=_service(store, chat, screens), user_id="u1",
    )
    return await OpenScreen().execute(ctx, {"screen": name})


async def test_an_agent_can_open_a_screen_and_its_clicks_still_skip_the_model(
    tmp_path: Path,
) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, spy = FakeChat(), SinkSpy()
    screens = ScreenRegistry()
    screens.register(CountingScreen())
    try:
        result = await _open_via_tool(store, chat, screens, "demo")

        assert result["opened"] == "demo"
        assert chat.posted_cards[0][1][0].text == "page 0"

        # The screen a turn opened is the same screen: a click on it redraws in
        # place, with no turn behind it. That is the whole point of the panel.
        state = chat.posted_cards[0][1][0].actions[0].context["state"]
        dispatcher = _dispatcher(store, chat, spy, screens)
        assert await dispatcher.redraw_screen(state, "", post_id="p1", user_id="u2", origin=ClickOrigin(user_id="u2")) is not None

        assert spy.submitted == []
        assert len(chat.posted_cards) == 1
        assert chat.updated[0][1][0].text == "page 1"
    finally:
        await store.close()


async def test_asking_for_a_panel_that_does_not_exist_names_the_ones_that_do(
    tmp_path: Path,
) -> None:
    from crucible.tools.base import ToolError

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    screens = ScreenRegistry()
    screens.register(CountingScreen())
    try:
        with pytest.raises(ToolError) as exc:
            await _open_via_tool(store, FakeChat(), screens, "nope")

        assert "demo" in str(exc.value)
    finally:
        await store.close()


async def test_what_a_screen_tells_the_clicker_alone_is_kept_out_of_the_message(tmp_path: Path) -> None:
    """A link meant for one person travels beside the redraw, never in the
    message everyone in the conversation sees."""
    from crucible.interactions.screens import Redrawn, ScreenState, View

    class Whispering:
        command = "whisper"

        async def render(self, state, *, user_id):
            return View.of("everyone sees this", private_note=f"only {user_id} sees this")

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, spy = FakeChat(), SinkSpy()
    screens = ScreenRegistry()
    screens.register(Whispering())
    dispatcher = _dispatcher(store, chat, spy, screens)
    try:
        await dispatcher.open_screen(
            "assistant", "whisper", channel_id="ch1", conversation_id="ch1", kind="dm", user_id="u1",
        )
        state = ScreenState("whisper", agent="assistant").encode()
        redrawn = await dispatcher.redraw_screen(state, "", post_id="p1", user_id="u7", origin=ClickOrigin(user_id="u7"))
        assert redrawn == Redrawn("only u7 sees this")
        assert all("only" not in card.text for _, cards in chat.updated for card in cards)
    finally:
        await store.close()


class PrivatePanel:
    command = "private"
    direct_only = True

    def __init__(self) -> None:
        self.renders: list = []

    async def render(self, state, *, user_id):
        self.renders.append(state)
        return View.of(f"opened at {state.data}", (screen_action(state, id="x", label="X"),))


async def test_a_direct_only_screen_is_refused_to_an_agent_outside_a_direct_message(tmp_path: Path) -> None:
    """The guard is in refusal() itself, so the tool path cannot skip it: an
    agent in a channel posts nothing a person typing the command could not."""
    from crucible.ports.chat.types import KIND_CHANNEL, KIND_DM

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, panel = FakeChat(), PrivatePanel()
    screens = ScreenRegistry()
    screens.register(panel)
    service = _service(store, chat, screens)
    try:
        channel, _ = await store.get_or_create("assistant", "ch1", "ch1", KIND_CHANNEL, user_id="u1")
        assert not await service.open_screen("assistant", channel.runtime_session_id, "private", user_id="u1")
        assert chat.posted_cards == [] and panel.renders == []

        dm, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM, user_id="u1")
        assert await service.open_screen(
            "assistant", dm.runtime_session_id, "private", user_id="u1", data={"focus": "x"},
        )
        assert chat.posted_cards[0][1][0].text == "opened at {'focus': 'x'}"
    finally:
        await store.close()


async def test_a_click_tells_the_screen_which_message_it_is_drawn_in(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, panel = FakeChat(), PrivatePanel()
    screens = ScreenRegistry()
    screens.register(panel)
    try:
        state = ScreenState("private", agent="assistant", data={"focus": "x"}, post_id="forged")
        assert "forged" not in state.encode()  # the platform says it, not the state
        await _dispatcher(store, chat, SinkSpy(), screens).redraw_screen(
            state.encode(), "", post_id="p9", user_id="u1", origin=ClickOrigin(user_id="u1"),
        )
        assert panel.renders[-1].post_id == "p9" and panel.renders[-1].data == {"focus": "x"}
    finally:
        await store.close()


async def test_the_stop_command_ends_the_turn_and_answers_privately(tmp_path: Path) -> None:
    """The stop word is a command the engine owns without a view: the turn in
    flight is told to end through the agent's sink, and the person who asked
    hears whether there was one. No stop word configured: it is an agent's
    command like any other."""
    from crucible.interactions.results import TURN_STOP_ANSWERS
    from crucible.ports.chat.flow import TurnStop

    class StoppableSpy(SinkSpy):
        def __init__(self, running: bool) -> None:
            super().__init__()
            self.running = running
            self.stopped: list[str] = []
            self.gateways: list[str] = []
            self.stoppers: list[str] = []

        async def stop(self, conversation_id: str, *, gateway: str = "", user_id: str = "") -> TurnStop:
            self.stopped.append(conversation_id)
            self.gateways.append(gateway)
            self.stoppers.append(user_id)
            return TurnStop.STOPPED if self.running else TurnStop.NOTHING_RUNNING

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat = FakeChat()
    try:
        spy = StoppableSpy(running=True)
        dispatcher = InteractionDispatcher(
            store, presence_of(chat, sink=spy), PendingUiRequests(), store, screens=ScreenRegistry(), stop_command="stop",
        )
        opened = await dispatcher.open_screen(
            "assistant", "/stop", channel_id="ch1", conversation_id="th1", kind="thread", user_id="u1", gateway="mattermost",
        )
        assert (opened.owned, opened.answer) == (True, TURN_STOP_ANSWERS[TurnStop.STOPPED])
        assert spy.stopped == ["th1"] and spy.gateways == ["mattermost"] and spy.submitted == []  # the sink does the keying
        assert spy.stoppers == ["u1"]  # who typed it: the turn is its person's to stop
        assert chat.posted_cards == [] and chat.replies == []  # nothing drawn: the turn says so itself
        idle = StoppableSpy(running=False)
        dispatcher = InteractionDispatcher(store, presence_of(chat, sink=idle), PendingUiRequests(), store, stop_command="stop")
        opened = await dispatcher.open_screen("assistant", "stop", channel_id="dm1", conversation_id="dm1", kind="dm", user_id="u1")
        assert opened.answer == TURN_STOP_ANSWERS[TurnStop.NOTHING_RUNNING]
        # A sink that cannot stop a turn, and no stop word at all.
        plain = InteractionDispatcher(store, presence_of(chat, sink=SinkSpy()), PendingUiRequests(), store, stop_command="stop")
        assert (await plain.open_screen("assistant", "stop", channel_id="dm1", conversation_id="dm1", kind="dm", user_id="u1")).answer == TURN_STOP_ANSWERS[TurnStop.UNAVAILABLE]
        off = InteractionDispatcher(store, presence_of(chat, sink=StoppableSpy(True)), PendingUiRequests(), store)
        assert (await off.open_screen("assistant", "stop", channel_id="dm1", conversation_id="dm1", kind="dm", user_id="u1")).owned is False
        assert off.stop_command == ""
    finally:
        await store.close()


async def test_a_click_reaches_the_flow_with_its_facts_and_the_model_with_its_value(tmp_path: Path) -> None:
    """The synthetic message a click becomes carries the value as its text —
    what the agent hears — and the control's id, the application's data and
    the interaction it answered as ``click``, for the application alone."""
    from crucible.ports.chat.types import Click
    from crucible.store.base import InteractionRecord

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    chat, spy = FakeChat(), SinkSpy()
    try:
        await store.create_interaction(InteractionRecord(
            interaction_id="i1", token="tok", agent="assistant", channel_id="ch1", conversation_id="root1",
            kind="thread", created_at="2026-01-01T00:00:00+00:00", gateway="mattermost",
        ))
        dispatcher = InteractionDispatcher(store, presence_of(chat, sink=spy), PendingUiRequests(), store)
        await dispatcher.consume_action(
            "tok", "plan-approve:fd01", "u1", action_id="approve", data="fd01",
            origin=ClickOrigin(user_id="u1", action_id="approve"),
        )
        (msg,) = spy.submitted
        assert msg.text == "plan-approve:fd01" and msg.synthetic is True
        assert msg.click == Click(action_id="approve", data="fd01", interaction_id="i1")
        assert "fd01" not in msg.text or msg.text == "plan-approve:fd01"  # the data travels beside the text, not in it
    finally:
        await store.close()
