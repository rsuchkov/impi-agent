# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Screens: commands the ENGINE answers, and clicks that redraw them.

Most commands belong to an agent — they become a turn. A few belong to the
engine itself (browsing the skill library, listing agents): the answer is a fact,
not a judgement, so running a model to produce it would be slower, costlier and
less reliable. Those are **screens**.

A screen is a pure function of its state: given a ``ScreenState`` it returns a
``View`` (text + actions). A click carries the next state back, the engine calls
the screen again and **rewrites the same message** — so paging through a list
never starts a turn and never posts a new message. This is the interaction kind
that sits beside the two existing ones (a blocking mid-turn request, and a
fire-and-forget widget whose click feeds the agent).
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from crucible.ports.chat.client import ChatClient
from crucible.ports.chat.types import KIND_DM, Action, Card, Choice, ConversationRef

# Marks a click as belonging to a screen, and names which one. The value rides in
# the action context (Mattermost echoes it; Slack packs it into the button value),
# so no store row is needed to route a redraw.
SCREEN_KEY = "screen"
STATE_KEY = "state"


@dataclass(frozen=True)
class ScreenState:
    """Where the viewer is. ``screen`` is which screen; ``data`` is its own bookkeeping
    (a page number, the selected item) — small, opaque and round-tripped through
    the platform, so a screen keeps no server-side session. ``agent`` is whose
    chat client posted the message, which is the client that must rewrite it."""

    screen: str
    agent: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    # The message this state is drawn in, when a click on it says — for a
    # screen that will want to redraw it later, outside a click. Not part of
    # the encoded state: the platform tells it with every click.
    post_id: str = ""

    def with_data(self, **updates: Any) -> "ScreenState":
        return replace(self, data={**self.data, **updates})

    def encode(self) -> str:
        return json.dumps(
            {"n": self.screen, "a": self.agent, "d": self.data}, separators=(",", ":")
        )

    @staticmethod
    def decode(raw: str) -> "ScreenState | None":
        try:
            payload = json.loads(raw)
            return ScreenState(
                screen=str(payload["n"]),
                agent=str(payload.get("a") or ""),
                data=dict(payload.get("d") or {}),
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class View:
    """What a screen renders: a message built from cards, each with its own text
    and its own controls (a row per item, its buttons beside it).

    ``private_note`` is a line for the person who clicked and nobody else — a
    link meant for them alone — delivered beside the redraw, never part of the
    message everyone sees. A gateway with no way to whisper answers it in its
    response to the click."""

    cards: tuple[Card, ...] = ()
    private_note: str = ""

    @staticmethod
    def of(
        text: str, actions: tuple[Action, ...] = (), *, accent: str = "", private_note: str = "",
    ) -> "View":
        """The single-card case — a block of text with controls under it."""
        return View(cards=(Card(text=text, actions=actions, accent=accent),), private_note=private_note)


# What a screen that opens only in a direct message (``direct_only = True``)
# answers anywhere else — to the person who typed the command, alone.
DIRECT_ONLY_TEXT = "This opens only in a direct message with me."


@dataclass(frozen=True)
class Redrawn:
    """A click a screen answered: the message is rewritten, and ``private_note``
    ("" for none) is what the clicker alone is told."""

    private_note: str = ""


@dataclass(frozen=True)
class ScreenOpened:
    """What became of a command the engine might own.

    ``answer`` is a message for the person who asked and nobody else: a screen
    that will not appear here has not been drawn, so there is nothing posted to
    carry the reason; a command that acted without a view (stopping the turn)
    has only this to say what it did.
    """

    owned: bool
    answer: str = ""


class Screen(Protocol):
    """One engine-answered command. ``command`` is the trigger word it binds to:
    a screen with ``command = "skills"`` answers ``/skills`` and nothing else, so
    the platform's slash command must use that exact word. ``render`` is called
    for the first view and for every click, with the state the click carried."""

    command: str

    async def render(self, state: ScreenState, *, user_id: str) -> View: ...


# A screen may also declare ``listed = False``: registered, so its clicks route
# to it, but not among the names a caller is offered — for a screen that only
# ever appears because the engine posted it, and would open empty by hand.
# And ``direct_only = True``: it shows the person's own things, so it opens in
# their direct message with the agent and is refused (DIRECT_ONLY_TEXT)
# anywhere else.


class Admitting(Protocol):
    """A screen that decides who may open it, and where.

    Separate from ``render`` on purpose. A refusal is not a view: drawing one
    would mean posting "you may not see this" into the very conversation the
    screen was refusing to appear in, and for a screen whose content is
    sensitive the refusal has to be the reason nothing was posted at all —
    rather than something drawn instead of the content.

    ``ref`` is where the command was invoked, and is ``None`` on a click: a
    message already exists there, so what is left to decide is who may drive it.
    Returning "" admits; any other string is the reason, delivered privately to
    whoever asked.
    """

    async def admits(self, *, user_id: str, ref: ConversationRef | None) -> str: ...


async def refusal(
    screen: Screen, *, user_id: str, ref: ConversationRef | None, kind: str | None = None,
) -> str:
    """Why this screen will not open, or "" — including for the screens that
    never refuse.

    ``kind`` is the kind of conversation it is being opened in; None for a
    click on a message that already exists. A ``direct_only`` screen is
    refused in anything but a direct message here, for every way of opening
    it. The rest is asked of the few screens that implement ``Admitting``. A
    guard the caller cannot forget to invoke is worth more than one every
    screen has to remember to write.
    """
    if kind is not None and kind != KIND_DM and getattr(screen, "direct_only", False):
        return DIRECT_ONLY_TEXT
    admits = getattr(screen, "admits", None)
    if admits is None:
        return ""
    return await admits(user_id=user_id, ref=ref)


ScreenRenderer = Callable[[ScreenState, str], Awaitable[View]]


class ScreenRegistry:
    """The screens this engine answers, keyed by trigger word: a command reaches
    a screen when its word matches (``/skills`` and ``skills`` are the same key).

    An application registers what it wants to expose; anything not registered
    stays an ordinary agent command, so adding a screen never changes how the
    existing ones behave.
    """

    def __init__(self) -> None:
        self._screens: dict[str, Screen] = {}

    def register(self, screen: Screen) -> None:
        """Bind a screen to its trigger word — after this, that command never
        reaches an agent."""
        self._screens[screen.command] = screen

    def get(self, name: str) -> Screen | None:
        return self._screens.get(name.lstrip("/").strip().lower())

    def handles(self, name: str) -> bool:
        return self.get(name) is not None

    def names(self) -> tuple[str, ...]:
        """The words this engine answers itself — what a caller may ask for, and
        what to name back when it asks for something else. A screen that is
        registered only to route its own clicks (``listed = False``) is not one
        of them."""
        return tuple(sorted(
            name for name, screen in self._screens.items()
            if getattr(screen, "listed", True)
        ))

    def __bool__(self) -> bool:
        return bool(self._screens)


def screen_action(
    state: ScreenState, *, id: str, label: str, value: str = "", style: str = "",
    kind: str = "button", options: tuple[Choice, ...] = (),
) -> Action:
    """A control that redraws its screen with ``state`` instead of running a turn."""
    return Action(
        id=id,
        label=label,
        value=value,
        style=style,
        kind=kind,
        options=options,
        context={SCREEN_KEY: state.screen, STATE_KEY: state.encode()},
    )


def state_from_context(context: dict[str, Any]) -> ScreenState | None:
    """The state a click carried, or None when the click isn't a screen's."""
    if not context.get(SCREEN_KEY):
        return None
    return ScreenState.decode(str(context.get(STATE_KEY) or ""))


async def post_first_view(
    screen: Screen,
    poster: ChatClient,
    ref: ConversationRef,
    *,
    agent: str,
    user_id: str,
    callback_url: str,
    data: dict[str, Any] | None = None,
) -> None:
    """Render a screen's opening view and post it as ``agent``.

    Shared by the ways a screen is opened — a slash command, an agent reaching
    for it mid-turn, the engine posting it from a tool — so all produce the
    same message, and every click on it afterwards takes the same engine-only
    path. ``data`` is the state it opens in; none = its first page."""
    view = await screen.render(
        ScreenState(screen=screen.command, agent=agent, data=dict(data or {})), user_id=user_id
    )
    await poster.post_cards(ref, list(view.cards), callback_url=callback_url)
