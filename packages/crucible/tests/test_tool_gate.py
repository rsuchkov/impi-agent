# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The confirmation a tool declares, enforced by the server (interactions/toolgate.py).

The gate that matters is this one. The runtime's extension asks before it makes
the call, but the token it authenticates with lives in the agent's own
environment — so a shell in that container can POST the tool server directly and
never see the question. These tests are mostly about that call being refused.

The other half is the window: a human can say "yes, for a while", and the second
call inside it does not ask again.
"""

import asyncio
import contextlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from crucible import builtin_tools, python_runs
from crucible.approvals import (
    ANSWER_DENY,
    ANSWER_ONCE,
    APPROVAL_KEY,
    ApprovalOutcome,
    PendingApprovals,
    card_markdown,
)
from crucible.approvals.card import card_rows
from crucible.config import ToolSettings
from crucible.interactions import toolgate
from crucible.interactions.toolgate import ToolGate, tool_scope
from crucible.ports.agent.confirmation import ConfirmOutcome
from crucible.ports.chat.directory import AgentInfo
from crucible.ports.chat.types import (
    ACTION_SELECT,
    KIND_DM,
    ApprovalCard,
    CallPreview,
    Choice,
    ConversationRef,
    Form,
    FormField,
    PreviewRow,
)
from crucible.ports.tool_policy import Refuse, ToolCall
from crucible.store.base import KIND_TOOL
from crucible.store.sql import SqlStore, sqlite_url
from crucible.tools.base import CAP_CONFIRMATION, Tool, ToolContext
from crucible.tools.registry import ToolRegistry, build_registry
from crucible.tools.runner import (
    DECLINED_ERROR,
    NO_APPROVER_ERROR,
    NOBODY_WAITS_ERROR,
    UNANSWERED_ERROR,
    ToolRunner,
)
from crucible.tools.server import ToolServer
from crucible.tools.wiring import ToolWiring, _gate_tools

AGENTS = [
    AgentInfo(name="assistant", role="r", description="", username="assistant", user_id="bot-1")
]
TOKEN = {"X-Tool-Token": "secret-tok"}
CLICKER = "uid-roman"


class Dangerous(Tool):
    name = "dangerous"
    description = "does something worth asking about"
    parameters: dict[str, Any] = {"type": "object", "properties": {}}
    requires_confirmation = True

    def __init__(self) -> None:
        self.ran = 0
        self.preview: CallPreview | None = None
        self.described: list[ToolContext] = []
        self.ran_with: list[dict[str, Any]] = []

    async def describe(self, ctx: ToolContext, args: dict[str, Any]) -> CallPreview | None:
        self.described.append(ctx)
        return self.preview

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        self.ran += 1
        self.ran_with.append(dict(args))
        return {"ok": True}


class Harmless(Tool):
    name = "harmless"
    description = "does not need asking about"
    parameters: dict[str, Any] = {"type": "object", "properties": {}}
    requires_confirmation = False

    def __init__(self) -> None:
        self.ran = 0

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        self.ran += 1
        return {"ok": True}


class FakeDirectory:
    def agent_user_ids(self):
        return frozenset(a.user_id for a in AGENTS)

    def list_agents(self):
        return list(AGENTS)


@dataclass
class Posted:
    text: str
    actions: list
    post_id: str
    card: ApprovalCard | None = None
    ref: ConversationRef | None = None  # where it was posted


@dataclass
class Updated:
    post_id: str
    card: ApprovalCard
    actions: list


class FakePoster:
    def __init__(self) -> None:
        self.posts: list[Posted] = []
        self.updated: list[Updated] = []
        self.retracted: list[tuple[str, str]] = []

    async def post_actions(self, ref, text, actions, *, callback_url) -> str:
        self.posts.append(Posted(text, list(actions), f"post-{len(self.posts) + 1}"))
        return self.posts[-1].post_id

    async def post_confirmation(self, ref, card, actions, *, callback_url) -> str:
        # The text form, as a chat platform would show it, so the assertions on
        # what a person reads stay readable; the card itself beside it.
        self.posts.append(Posted(card_markdown(card), list(actions), f"post-{len(self.posts) + 1}", card, ref))
        return self.posts[-1].post_id

    async def update_confirmation(self, post_id, card, actions=None, *, callback_url="") -> None:
        self.updated.append(Updated(post_id, card, list(actions or [])))

    async def retract(self, post_id: str, text: str) -> None:
        self.retracted.append((post_id, text))


class ViewingPoster(FakePoster):
    """A poster whose platform has a view of the conversation (ConversationView)."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting: list[tuple[str, bool]] = []

    async def set_busy(self, ref, busy: bool) -> None:
        return None

    async def set_waiting(self, ref, waiting: bool) -> None:
        self.waiting.append((ref.conversation_id, waiting))


@dataclass
class FakePresence:
    chat: FakePoster
    by_gateway: dict[str, FakePoster] | None = None

    def poster(self, agent: str, gateway: str = ""):
        if self.by_gateway and gateway in self.by_gateway:
            return self.by_gateway[gateway]
        return self.chat

    def sink(self, agent: str):
        return None


class FakeClock:
    """A TurnClock that remembers which session was paused, and when."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def human_wait(self, session_id: str):
        return self._pause(session_id)

    @contextlib.asynccontextmanager
    async def _pause(self, session_id: str):
        self.events.append(("enter", session_id))
        try:
            yield
        finally:
            self.events.append(("exit", session_id))


@dataclass
class Rig:
    server: ToolServer
    store: SqlStore
    poster: FakePoster
    approvals: PendingApprovals
    tool: Dangerous
    plain: Harmless
    session: str
    port: int
    clock: FakeClock


async def _rig(tmp_path: Path, *, gated: bool = True, **over) -> Rig:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM)
    poster = FakePoster()
    approvals = PendingApprovals()
    gate = ToolGate(
        FakePresence(poster, over.pop("by_gateway", None)), store, store, approvals,  # type: ignore[arg-type]
        callback_url="http://engine/interact",
        timeout_s=over.pop("timeout_s", 5.0),
        max_grant_s=over.pop("max_grant_s", 900),
        max_grant_s_by_gateway=over.pop("max_grant_s_by_gateway", None),
        approvers=frozenset(over.pop("approvers", ())),
        replica_id=over.pop("replica_id", ""),
        people=over.pop("people", None),
        telemetry=over.pop("telemetry", None),
        places=over.pop("places", None),
        events=over.pop("events", None),
        turns=over.pop("turns", None),
        call_grant_ttl_s=over.pop("call_grant_ttl_s", 86400),
        card_inputs=over.pop("card_inputs", None),
        **({"clock": over.pop("gate_clock")} if "gate_clock" in over else {}),
    )
    dangerous, plain = Dangerous(), Harmless()
    clock = FakeClock()
    registry = ToolRegistry((dangerous, plain))  # type: ignore[arg-type]
    server = ToolServer(
        ToolRunner(
            registry,
            directory=FakeDirectory(),  # type: ignore[arg-type]
            admins={},
            allowlists={"assistant": frozenset({"dangerous", "harmless"})},
            tool_gate=gate if gated else None,  # type: ignore[arg-type]
            clock=clock,
            call_policies=over.pop("call_policies", ()),
        ),
        tokens={"secret-tok": "assistant"},
        port=0,
    )
    await server.start()
    return Rig(
        server, store, poster, approvals, dangerous, plain, record.runtime_session_id, server.port, clock
    )


async def _call(rig: Rig, name: str, *, conversation: str = "") -> int:
    status, _ = await _call_told(rig, name, conversation=conversation)
    return status


async def _call_told(rig: Rig, name: str, *, conversation: str = "", args: dict | None = None) -> tuple[int, str]:
    """The status and what the model is told — the error text, or ""."""
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"http://127.0.0.1:{rig.port}/tool/{name}",
            json=args or {},
            headers={**TOKEN, "X-Runtime-Session": conversation or rig.session},
        ) as response:
            body = await response.json()
            return response.status, str(body.get("error", ""))


async def _answer(rig: Rig, value: str) -> Posted:
    for _ in range(400):
        for card in reversed(rig.poster.posts):
            token = str(card.actions[0].context.get(APPROVAL_KEY, ""))
            if token and rig.approvals.pending(token):
                rig.approvals.resolve(token, value, CLICKER)
                return card
        await asyncio.sleep(0.005)
    raise AssertionError("nobody was asked")


async def _close(rig: Rig) -> None:
    await rig.server.stop()
    await rig.store.close()


# -- the bypass ----------------------------------------------------------------


async def test_a_call_that_skips_the_runtime_is_still_asked_about(tmp_path: Path) -> None:
    """The whole point: this request never went through the extension, and it
    still has to wait for a human."""
    rig = await _rig(tmp_path)
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, ANSWER_ONCE)
        assert await pending == 200
        assert rig.tool.ran == 1
        # The verdict as a code too, for a program drawing its own line.
        assert (rig.poster.updated[-1].card.verdict, rig.poster.updated[-1].card.grant_s) == ("allowed_once", 0)
    finally:
        await _close(rig)


def test_a_refusal_says_the_call_did_not_run_and_what_to_do_next() -> None:
    """A model told only "declined" has answered the person "done". Every way a
    card ends without a yes says that nothing ran, and names the next step."""
    for error in (DECLINED_ERROR, UNANSWERED_ERROR, NOBODY_WAITS_ERROR):
        assert "the call did not run" in error
    for error in (DECLINED_ERROR, UNANSWERED_ERROR):
        assert "nothing was done" in error
    for error in (DECLINED_ERROR, UNANSWERED_ERROR, NO_APPROVER_ERROR):
        assert "tell the user" in error.lower()
    for error in (DECLINED_ERROR, UNANSWERED_ERROR, NO_APPROVER_ERROR, NOBODY_WAITS_ERROR):
        assert "not retry" in error
    assert DECLINED_ERROR.startswith("declined by the user")


async def test_a_refusal_means_the_tool_does_not_run(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    try:
        pending = asyncio.create_task(_call_told(rig, "dangerous"))
        await _answer(rig, ANSWER_DENY)
        assert await pending == (403, DECLINED_ERROR)
        assert rig.tool.ran == 0
        assert rig.poster.updated[-1].card.verdict == "denied"
    finally:
        await _close(rig)


async def test_nobody_answering_is_a_refusal_the_model_can_tell_from_a_no(tmp_path: Path) -> None:
    """Silence refuses the call, like a no — but the model is told it was
    silence: a person who is away may still be asked when they are back, a
    person who said no may not."""
    rig = await _rig(tmp_path, timeout_s=0.05)
    try:
        status, told = await _call_told(rig, "dangerous")
        assert status == 403
        assert "nobody answered" in told and "not a refusal" in told
        assert "declined" not in told
        assert rig.tool.ran == 0
        # Closed as a card, not a sentence: the same post, the verdict for a headline.
        closed = rig.poster.updated[-1]
        assert closed.post_id == rig.poster.posts[-1].post_id and closed.actions == []
        assert "in time" in closed.card.headline and "dangerous" in closed.card.headline
        assert closed.card.expires_at == ""  # nothing left to count down to
        assert closed.card.verdict == "expired"
        assert rig.poster.retracted == []
        assert (await rig.store.list_audit())[0].decision == "timeout"
    finally:
        await _close(rig)


async def test_with_no_gate_a_confirmed_tool_is_refused_not_run(tmp_path: Path) -> None:
    """Fail closed. A composition with no way to ask cannot answer yes on a
    human's behalf."""
    rig = await _rig(tmp_path, gated=False)
    try:
        assert await _call(rig, "dangerous") == 403
        assert rig.tool.ran == 0
    finally:
        await _close(rig)


async def test_a_tool_that_needs_no_confirmation_is_not_gated(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    try:
        assert await _call(rig, "harmless") == 200
        assert rig.plain.ran == 1
        assert rig.poster.posts == []  # nobody was disturbed
    finally:
        await _close(rig)


# -- the card ------------------------------------------------------------------


async def test_the_card_shows_what_the_tool_says_the_call_would_do(tmp_path: Path) -> None:
    """The arguments are the model's account; the preview is the tool's — read
    from the system, with the current value beside the new one."""
    rig = await _rig(tmp_path)
    rig.tool.preview = CallPreview(
        title="move IPA-7 to another status",
        rows=(
            PreviewRow("Issue", "IPA-7 — Fix the login page"),
            PreviewRow("Status", "Done", before="In Progress"),
        ),
        danger=True,
    )
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        card = await _answer(rig, ANSWER_ONCE)
        assert await pending == 200
        assert "⚠️" in card.text
        assert "⚠️ **move IPA-7 to another status**" in card.text  # the title is the heading
        assert "**Issue:** `IPA-7 — Fix the login page`" in card.text
        assert "**Status:** `In Progress → Done`" in card.text
        assert "Arguments" not in card.text
        # describe() ran with the same context execute() gets: as the caller.
        assert [ctx.agent_name for ctx in rig.tool.described] == ["assistant"]
        assert rig.tool.described[0].runtime_session_id == rig.session
    finally:
        await _close(rig)


async def test_a_preview_that_fails_leaves_the_arguments_on_the_card(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)

    async def boom(ctx, args):
        raise RuntimeError("the record could not be read")

    rig.tool.describe = boom  # type: ignore[method-assign]
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        card = await _answer(rig, ANSWER_ONCE)
        assert await pending == 200  # the decision was still possible
        assert "⚙️" in card.text and "wants to run dangerous" in card.text
    finally:
        await _close(rig)


# -- the caller hangs up -------------------------------------------------------


async def _call_and_hang_up(rig: Rig, name: str, *, after: float) -> None:
    """Start a call and drop the connection ``after`` seconds — what the
    runtime's extension does when the turn is aborted or it gives up waiting."""
    timeout = aiohttp.ClientTimeout(total=after)
    with contextlib.suppress(asyncio.TimeoutError, aiohttp.ClientError):
        async with aiohttp.ClientSession(timeout=timeout) as session:
            await session.post(
                f"http://127.0.0.1:{rig.port}/tool/{name}",
                json={}, headers={**TOKEN, "X-Runtime-Session": rig.session},
            )


async def test_a_call_abandoned_while_waiting_cannot_be_approved_later(tmp_path: Path) -> None:
    """The model was told the call failed; a click after that must not run it —
    not now, not as a duplicate of the retry the model is about to make."""
    rig = await _rig(tmp_path)
    try:
        await _call_and_hang_up(rig, "dangerous", after=0.2)
        for _ in range(400):
            if rig.poster.updated:
                break
            await asyncio.sleep(0.005)
        card = rig.poster.posts[0]
        token = str(card.actions[0].context[APPROVAL_KEY])
        assert not rig.approvals.pending(token)
        assert [(u.post_id, u.card.headline) for u in rig.poster.updated] == [
            (card.post_id, toolgate._ABANDONED.format(tool="dangerous")),
        ]
        assert rig.poster.updated[-1].card.verdict == "withdrawn"
        assert rig.approvals.resolve(token, ANSWER_ONCE, CLICKER).name == "NOT_MINE"
        assert rig.tool.ran == 0
        # Written after the card is drawn withdrawn: waited for, not assumed.
        audit = await rig.store.list_audit()
        for _ in range(400):
            if audit:
                break
            await asyncio.sleep(0.005)
            audit = await rig.store.list_audit()
        assert [row.decision for row in audit] == ["abandoned"]
    finally:
        await _close(rig)


# -- the turn's clock ----------------------------------------------------------


async def test_the_turn_clock_is_paused_while_the_gate_waits(tmp_path: Path) -> None:
    """A person deciding is not the runtime being stuck: the wait for the card
    is taken out of the turn's timeout — for exactly the session that is waiting,
    and only for as long as it waits."""
    rig = await _rig(tmp_path)
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        for _ in range(400):
            if rig.clock.events:
                break
            await asyncio.sleep(0.005)
        assert rig.clock.events == [("enter", rig.session)]  # paused, and still paused
        await _answer(rig, ANSWER_ONCE)
        assert await pending == 200
        assert rig.clock.events == [("enter", rig.session), ("exit", rig.session)]

        await _call(rig, "harmless")
        assert len(rig.clock.events) == 2  # nothing to wait for, nothing paused
    finally:
        await _close(rig)


# -- windows -------------------------------------------------------------------


async def test_a_window_stops_the_next_call_from_asking(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, "grant:900")
        assert await pending == 200

        assert await _call(rig, "dangerous") == 200
        assert rig.tool.ran == 2
        assert len(rig.poster.posts) == 1  # asked once, ran twice
        assert [row.decision for row in await rig.store.list_audit()] == [
            "reused_grant", "approved_grant",
        ]
    finally:
        await _close(rig)


async def test_the_window_is_capped_however_it_was_asked_for(tmp_path: Path) -> None:
    rig = await _rig(tmp_path, max_grant_s=300)
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        card = await _answer(rig, "grant:86400")
        await pending
        dropdown = next(a for a in card.actions if a.kind == ACTION_SELECT)
        assert [c.value for c in dropdown.options] == ["grant:60", "grant:300"]
        grant = (await rig.store.list_grants(now="2000-01-01T00:00:00+00:00"))[0]
        assert grant.kind == KIND_TOOL and grant.scope == tool_scope("dangerous", rig.session)
    finally:
        await _close(rig)


async def test_a_window_belongs_to_the_conversation_it_was_opened_in(tmp_path: Path) -> None:
    """The people who were asked are the people the window covers. Another
    conversation of the same agent — someone else talking to it, who saw no
    card — is asked afresh."""
    rig = await _rig(tmp_path, timeout_s=0.05)
    other, _ = await rig.store.get_or_create("assistant", "dm2", "dm2", KIND_DM)
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, "grant:900")
        assert await pending == 200

        # Same agent, same tool, a different conversation: asked, and (nobody
        # answering within the short timeout) refused.
        assert await _call(rig, "dangerous", conversation=other.runtime_session_id) == 403
        assert rig.tool.ran == 1
        assert len(rig.poster.posts) == 2
        # The first conversation's window is still open.
        assert await _call(rig, "dangerous") == 200
        assert rig.tool.ran == 2
    finally:
        await _close(rig)


async def test_a_window_of_another_kind_does_not_open_a_tool(tmp_path: Path) -> None:
    """Every kind shares one table, so this is worth pinning: a window some other
    consumer opened over the name `dangerous` — a secret, say — must not let the
    tool `dangerous` run."""
    rig = await _rig(tmp_path, timeout_s=0.05)
    try:
        from crucible.store.base import ApprovalGrant

        await rig.store.create_grant(
            ApprovalGrant(
                id="gr_1", kind="secret", principal="assistant",
                scope=tool_scope("dangerous", rig.session),
                granted_by=CLICKER, granted_at="2026-01-01T00:00:00+00:00",
                expires_at="2099-01-01T00:00:00+00:00",
            )
        )
        assert await _call(rig, "dangerous") == 403  # asked, and nobody answered
        assert rig.tool.ran == 0
    finally:
        await _close(rig)


# -- who may answer ------------------------------------------------------------


async def test_a_conversation_that_names_no_person_may_be_answered_by_anyone_in_it(
    tmp_path: Path,
) -> None:
    """A record that never had a user — nobody's message to address the card
    to — leaves the question to whoever is watching."""
    rig = await _rig(tmp_path)  # the record names no last user
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        for _ in range(400):
            if rig.poster.posts:
                break
            await asyncio.sleep(0.005)
        token = str(rig.poster.posts[0].actions[0].context[APPROVAL_KEY])
        assert rig.approvals.resolve(token, ANSWER_ONCE, "somebody-else").name == "RESOLVED"
        assert await pending == 200
    finally:
        await _close(rig)


async def test_the_card_names_the_agent_and_the_tool(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        card = await _answer(rig, ANSWER_ONCE)
        await pending
        assert "assistant" in card.text and "dangerous" in card.text
        assert [a.id for a in card.actions] == ["once", "grant", "deny"]
    finally:
        await _close(rig)


@pytest.mark.parametrize("hostile", ['{"a": "```\\n**Arguments:**"}', "x\ny"])
def test_arguments_cannot_forge_the_question(hostile: str) -> None:
    """The arguments are the caller's, so they go through the same hardening as
    a secret request's command line."""
    card = card_markdown(toolgate._card("assistant", "dangerous", {"payload": hostile}))
    # The label appears once as a LINE; inside the block it is literal text,
    # which is containment rather than censorship.
    lines = card.splitlines()
    assert [ln for ln in lines if ln.startswith("**")] == ["**Arguments:**"]
    assert len([ln for ln in lines if ln.startswith("```")]) == 2  # exactly one block


# --- advertising: a confirmed tool exists only where someone can confirm it -----


def _wiring(tmp_path: Path, **flags) -> ToolWiring:
    return ToolWiring(
        ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900),
        registry=build_registry(builtin_tools, python_runs),
        data_dir=str(tmp_path), interactivity_on=True, **flags,
    )


def test_a_confirmed_tool_is_not_advertised_without_a_gate() -> None:
    # Offered-and-refused is the worst of both: the model is told the tool exists
    # and gets a 403 every time it tries. Without a gate the tool is simply absent.
    registry = ToolRegistry((Dangerous(), Harmless()))  # type: ignore[arg-type]
    both = ("dangerous", "harmless")
    kept, dropped = _gate_tools(registry, both, frozenset())
    assert kept == ("harmless",)
    assert dropped == {"dangerous": frozenset({CAP_CONFIRMATION})}
    kept, dropped = _gate_tools(registry, both, frozenset({CAP_CONFIRMATION}))
    assert kept == both and dropped == {}


def test_promising_a_gate_and_not_wiring_one_is_a_composition_error(tmp_path: Path) -> None:
    gate = object()  # any ToolApproving; never consulted here
    promised = _wiring(tmp_path, confirmations_on=True)
    with pytest.raises(ValueError, match="no tool_gate"):
        promised.build_runner(
            directory=FakeDirectory(), interaction_svc=None, dotenv_path=str(tmp_path / ".env"),  # type: ignore[arg-type]
        )
    unpromised = _wiring(tmp_path)
    with pytest.raises(ValueError, match="confirmations_on=False"):
        unpromised.build_runner(
            directory=FakeDirectory(), interaction_svc=None,  # type: ignore[arg-type]
            dotenv_path=str(tmp_path / ".env"), tool_gate=gate,  # type: ignore[arg-type]
        )
    # Both halves present: a runner, and a server over it.
    runner = promised.build_runner(
        directory=FakeDirectory(), interaction_svc=None,  # type: ignore[arg-type]
        dotenv_path=str(tmp_path / ".env"), tool_gate=gate,  # type: ignore[arg-type]
    )
    assert runner is not None
    assert promised.build_server(runner) is not None


async def test_a_refusal_for_want_of_anyone_to_ask_is_filed_under_the_same_scope(
    tmp_path: Path,
) -> None:
    rig = await _rig(tmp_path)
    try:
        # A session the store does not know: nowhere to post, nobody to ask —
        # and the model is told that, not that somebody said no.
        status, told = await _call_told(rig, "dangerous", conversation="assistant--stranger")
        assert status == 403
        assert "nobody to ask" in told and "declined" not in told
        rows = await rig.store.list_audit()
        assert [(r.decision, r.scope) for r in rows] == [
            ("no_approver", tool_scope("dangerous", "assistant--stranger")),
        ]
    finally:
        await _close(rig)


async def test_the_gate_asks_with_the_card_as_data(tmp_path: Path) -> None:
    """The gate renders nothing: the card goes out as data — who asks, what
    for, the facts, the deadline — and each channel draws it its own way."""
    from datetime import datetime, timedelta, timezone

    rig = await _rig(tmp_path, timeout_s=90.0)
    rig.tool.preview = CallPreview("move IPA-7", (PreviewRow("Status", "Done", before="Open"),), danger=True)
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        posted = await _answer(rig, ANSWER_ONCE)
        assert await pending == 200
        card = posted.card
        assert card is not None
        assert (card.agent, card.icon, card.danger) == ("assistant", "⚠️", True)
        assert card.headline == "wants to run dangerous."  # the engine's words only
        assert card.title == "move IPA-7" and card.tool == "dangerous"
        assert card.fields == (PreviewRow("Status", "Done", before="Open"),)  # what the call changes, alone
        remaining = datetime.fromisoformat(card.expires_at) - datetime.now(timezone.utc)
        assert timedelta(seconds=80) < remaining <= timedelta(seconds=90)
    finally:
        await _close(rig)


async def test_the_verdict_rewrites_the_card_with_its_facts_kept(tmp_path: Path) -> None:
    """The card is the history: what was allowed, for what, with the rows a
    person decided by still on it — and no buttons."""
    rig = await _rig(tmp_path)
    rig.tool.preview = CallPreview("move IPA-7", (PreviewRow("Status", "Done", before="Open"),))
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        asked = await _answer(rig, "grant:900")
        assert await pending == 200
        closed = rig.poster.updated[-1]
        assert closed.post_id == asked.post_id and closed.actions == []
        assert closed.card.headline == "Allowed for 15 min: dangerous."
        assert (closed.card.verdict, closed.card.grant_s) == ("allowed_for", 900)
        assert closed.card.fields == asked.card.fields  # type: ignore[union-attr]
        assert closed.card.expires_at == ""
        assert "Allowed for 15 min" in card_markdown(closed.card)
    finally:
        await _close(rig)


async def test_a_tool_with_a_display_name_is_named_by_it_and_keeps_its_id_as_a_row(tmp_path: Path) -> None:
    """A person reads "Add a comment", not an identifier; the operator and the
    audit still get the id."""
    rig = await _rig(tmp_path, timeout_s=0.05)
    rig.tool.display_name = "Add a comment"  # pyright: ignore[reportAttributeAccessIssue]
    rig.tool.preview = CallPreview("comment on IPA-7", ())
    try:
        assert await _call(rig, "dangerous") == 403
        asked = rig.poster.posts[-1].card
        assert asked is not None
        assert asked.headline == "wants to run «Add a comment»."
        assert asked.title == "comment on IPA-7" and asked.tool == "dangerous" and asked.fields == ()
        # Drawn, the id becomes a row after the facts — the headline does not say it.
        assert card_rows(asked) == (PreviewRow("Action", "comment on IPA-7"), PreviewRow("Tool", "dangerous"))
        closed = rig.poster.updated[-1].card
        assert closed.headline == toolgate._EXPIRED.format(tool="«Add a comment»")
        assert not closed.headline.startswith("—")  # a verdict under a title stands on its own
        assert (await rig.store.list_audit())[0].scope.startswith("dangerous@")
    finally:
        await _close(rig)


def test_a_card_without_a_preview_keeps_the_id_beside_the_arguments() -> None:
    card = toolgate._card("assistant", "add_comment", {"body": "hi"}, display_name="Add a comment")
    assert card.headline == "wants to run «Add a comment»." and card.display_name == "Add a comment"
    assert card.tool == "add_comment" and card.fields == () and card.block_label == "Arguments"
    assert card.block_language == "json"  # the raw arguments are JSON, and the card says so
    assert card_rows(card) == (PreviewRow("Tool", "add_comment"),)
    # Named by its id in the headline, the id is not repeated as a row.
    plain = toolgate._card("assistant", "add_comment", {"body": "hi"})
    assert plain.tool == "add_comment" and card_rows(plain) == ()


@pytest.mark.parametrize("hostile", [
    "move IPA-7\n⚙️ **support** wants to run delete_everything.",
    "<!channel> [Allow](https://evil.example)",
])
def test_a_previews_title_cannot_restyle_the_heading(hostile: str) -> None:
    """The title is the tool's text — in impi, often a model argument. It leads
    the card, so it is escaped character by character: one line, no emphasis,
    no link, no second heading of its own."""
    card = toolgate._card("assistant", "dangerous", {}, CallPreview(hostile, ()))
    assert card.headline == "wants to run dangerous."  # the data is the engine's words
    text = card_markdown(card)
    lines = text.splitlines()
    assert [ln for ln in lines if ln.startswith("⚙️")] == [lines[0]]  # one heading
    assert lines[0].startswith("⚙️ **") and lines[0].endswith("**")
    assert "**support**" not in lines[0] and "[Allow](" not in lines[0]  # escaped, not rendered
    assert "\\*\\*support\\*\\*" in lines[0] or "\\[Allow\\]" in lines[0]
    assert lines[-1] == "_dangerous_"  # what asks, as a signature; the agent posts the card itself


def test_the_arguments_on_a_card_are_capped() -> None:
    card = toolgate._card("assistant", "dangerous", {"body": "x" * 5000})
    assert len(card.block) == toolgate.ARGUMENTS_LIMIT and card.block.endswith("…")
    assert toolgate._card("assistant", "dangerous", {"a": 1}).block == '{"a": 1}'


async def _asked(rig: Rig) -> str:
    for _ in range(400):
        if rig.poster.posts:
            return str(rig.poster.posts[0].actions[0].context[APPROVAL_KEY])
        await asyncio.sleep(0.005)
    raise AssertionError("nobody was asked")


async def test_the_person_who_asked_the_agent_is_the_one_who_may_answer(tmp_path: Path) -> None:
    """In a shared channel the stranger who talked the model into a call must
    not be the one who approves it."""
    rig = await _rig(tmp_path)
    await rig.store.touch("assistant", "dm1", "uid-asker")
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        token = await _asked(rig)
        assert rig.approvals.resolve(token, ANSWER_ONCE, "uid-stranger").name == "NOT_ALLOWED"
        assert rig.approvals.pending(token)  # the card is still live for the asker
        assert rig.approvals.resolve(token, ANSWER_ONCE, "uid-asker").name == "RESOLVED"
        assert await pending == 200
    finally:
        await _close(rig)


async def test_named_approvers_replace_the_asker(tmp_path: Path) -> None:
    rig = await _rig(tmp_path, approvers=("uid-lead", "uid-ops"))
    await rig.store.touch("assistant", "dm1", "uid-asker")
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        token = await _asked(rig)
        assert rig.approvals.resolve(token, ANSWER_ONCE, "uid-asker").name == "NOT_ALLOWED"
        assert rig.approvals.resolve(token, ANSWER_ONCE, "uid-ops").name == "RESOLVED"
        assert await pending == 200
    finally:
        await _close(rig)



async def test_a_gateway_may_ask_who_may_answer_before_showing_the_card(tmp_path: Path) -> None:
    """``may_answer`` judges a person as ``resolve`` will judge their click:
    named approvers or anyone when nobody is named — and nothing once the
    question is over."""
    rig = await _rig(tmp_path, approvers=("uid-lead",))
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        token = await _asked(rig)
        assert rig.approvals.may_answer(token, "uid-lead") is True
        assert rig.approvals.may_answer(token, "uid-asker") is False
        assert rig.approvals.may_answer("no-such-token", "uid-lead") is False
        assert rig.approvals.resolve(token, ANSWER_ONCE, "uid-lead").name == "RESOLVED"
        assert rig.approvals.may_answer(token, "uid-lead") is False  # answered
        assert await pending == 200
    finally:
        await _close(rig)


async def test_a_gate_that_never_asked_says_why_and_the_model_does_not_retry(tmp_path: Path) -> None:
    """An application's own gate may refuse to put the question at all — a
    budget of questions spent, a policy — and the model hears its reason, apart
    from the three refusals that are about a person."""
    from crucible.approvals import NotAsked

    class Budget:
        async def confirm(self, agent, tool, args, *, runtime_session_id, preview=None, display_name="", grantable=True):
            return NotAsked("third write this turn without a question in between")

    rig = await _rig(tmp_path)
    rig.server._runner._tool_gate = Budget()  # the composition's choice of gate
    try:
        status, told = await _call_told(rig, "dangerous")
        assert status == 403
        assert told == "not asked: third write this turn without a question in between. Tell the user, and do not retry"
        assert rig.tool.ran == 0 and rig.poster.posts == []
    finally:
        await _close(rig)


async def test_a_previews_verbatim_block_reaches_the_card_whole(tmp_path: Path) -> None:
    """A tool that shows a script asks the person to read it as written: the
    preview's block goes to the card as its block, uncut — not as a row, and
    not trimmed the way raw arguments are."""
    rig = await _rig(tmp_path, timeout_s=90.0)
    script = "\n".join(f"line {i}: issue.update(x)" for i in range(400))
    rig.tool.preview = CallPreview(
        "run a script on IPA-7", (PreviewRow("Issue", "IPA-7"),), danger=True,
        block_label="Script", block=script,
    )
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        posted = await _answer(rig, ANSWER_ONCE)
        assert await pending == 200
        card = posted.card
        assert card is not None
        assert card.block == script and card.block_label == "Script"  # whole, past ARGUMENTS_LIMIT
        assert len(script) > toolgate.ARGUMENTS_LIMIT
        assert card.fields == (PreviewRow("Issue", "IPA-7"),)
        assert "Script" in card_markdown(card) and "line 399" in card_markdown(card)
    finally:
        await _close(rig)


async def test_the_card_is_posted_in_every_gateway_and_the_first_answer_closes_them_all(
    tmp_path: Path,
) -> None:
    """A conversation live in two gateways is asked in both; whichever copy is
    answered first settles it — the other click finds no question — and both
    copies then show the verdict."""
    from crucible.approvals.pending import ApprovalOutcome
    from crucible.ports.chat.types import KIND_THREAD
    from crucible.store.base import GatewayAddress

    slack = FakePoster()
    rig = await _rig(tmp_path, by_gateway={"slack": slack})
    try:
        await rig.store.set_gateway_address(
            "assistant", "dm1", "mattermost", GatewayAddress("dm1", "dm1", KIND_DM)
        )
        await rig.store.set_gateway_address(
            "assistant", "dm1", "slack", GatewayAddress("C9", "1700.1", KIND_THREAD)
        )
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mattermost")
        pending = asyncio.create_task(_call(rig, "dangerous"))
        card = await _answer(rig, ANSWER_ONCE)  # answered on the Mattermost copy
        assert await pending == 200
        assert len(slack.posts) == 1 and len(rig.poster.posts) == 1
        ref = slack.posts[0].ref
        assert ref is not None and (ref.channel_id, ref.thread_root_id) == ("C9", "1700.1")
        token = str(slack.posts[0].actions[0].context[APPROVAL_KEY])
        assert token == str(card.actions[0].context[APPROVAL_KEY])  # one question, two copies
        assert rig.approvals.resolve(token, ANSWER_DENY, CLICKER) is ApprovalOutcome.NOT_MINE  # 2nd click
        assert [u.card.headline for u in rig.poster.updated] == [u.card.headline for u in slack.updated]
        assert "Allowed once" in slack.updated[0].card.headline
    finally:
        await _close(rig)


async def test_the_asker_is_named_as_a_person_so_a_click_from_another_gateway_counts(tmp_path: Path) -> None:
    """The person who asked from the panel is the approver; their click on the
    Slack copy of the card arrives under a Slack id the application maps to
    the same person."""
    from crucible.approvals import ApprovalOutcome

    class _People:
        def key(self, gateway: str, user_id: str) -> str:
            return {("mattermost", CLICKER): "roman", ("slack", "U0123"): "roman"}.get((gateway, user_id), user_id)

    rig = await _rig(tmp_path, people=_People())
    try:
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, user_id=CLICKER, gateway="mattermost")  # the asker, on Mattermost
        pending = asyncio.create_task(_call(rig, "dangerous"))
        for _ in range(400):
            if rig.poster.posts:
                break
            await asyncio.sleep(0.005)
        token = str(rig.poster.posts[0].actions[0].context[APPROVAL_KEY])
        assert rig.approvals.resolve(token, ANSWER_ONCE, "U0123") is ApprovalOutcome.NOT_ALLOWED  # a raw id
        assert rig.approvals.resolve(token, ANSWER_ONCE, "roman") is ApprovalOutcome.RESOLVED  # the person
        assert await pending == 200
    finally:
        await _close(rig)


async def test_on_a_tasks_turn_the_approver_is_the_person_on_the_gateway_they_came_through(tmp_path: Path) -> None:
    """A turn one agent opened for another runs behind the engine's own door;
    the person behind it is known by the gateway they reached the asker
    through, which the turn's scope names — not by the door."""
    from crucible.approvals import ApprovalOutcome
    from crucible.ports.delegation import ON_BEHALF_OF_GATEWAY_ATTRIBUTE
    from crucible.ports.turn import TurnScope
    from crucible.turns import TurnRegistry

    class _People:
        def key(self, gateway: str, user_id: str) -> str:
            return {("slack", "U0123"): "roman"}.get((gateway, user_id), f"{gateway}:{user_id}")

    from crucible.ports.telemetry import CardAnswered

    turns = TurnRegistry()
    telemetry = _Telemetry()
    rig = await _rig(tmp_path, people=_People(), turns=turns, telemetry=telemetry)
    try:
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, user_id="U0123", gateway="trusted-delegation")
        async with turns.bind(rig.session, TurnScope(turn_id="t", attributes={ON_BEHALF_OF_GATEWAY_ATTRIBUTE: "slack"})):
            pending = asyncio.create_task(_call(rig, "dangerous"))
            for _ in range(400):
                if rig.poster.posts:
                    break
                await asyncio.sleep(0.005)
            token = str(rig.poster.posts[0].actions[0].context[APPROVAL_KEY])
            assert rig.approvals.resolve(token, ANSWER_ONCE, "trusted-delegation:U0123") is ApprovalOutcome.NOT_ALLOWED  # the door is nobody
            assert rig.approvals.resolve(token, ANSWER_ONCE, "roman") is ApprovalOutcome.RESOLVED  # the person, as Slack knows them
            assert await pending == 200
        (card,) = [e for e in telemetry.events if isinstance(e, CardAnswered)]
        assert card.turn_id == "t"  # the card is the turn's
    finally:
        await _close(rig)


async def test_on_a_trusted_tasks_turn_the_card_and_the_wait_are_the_askers_conversations(tmp_path: Path) -> None:
    """The gate asks through the door, as through any gateway's client, and
    tells it the turn waits; the door puts both where the person is — the
    card on every gateway the asker's conversation is live in, the wait on
    the one the asker's turn runs on."""
    from crucible.gateways.delegation import TrustedDelegationChatClient
    from crucible.interactions.delegation import TrustedLinkRegistry
    from crucible.ports.delegation import TrustedLink

    links = TrustedLinkRegistry()
    slack, panel = ViewingPoster(), ViewingPoster()
    slack_ref = ConversationRef(channel_id="D1", conversation_id="100.1", message_id="100.1", thread_root_id="100.1")
    panel_ref = ConversationRef(channel_id="issue-7", conversation_id="issue-7", message_id="m1", thread_root_id="")
    links.register("dm1", TrustedLink(
        asker="assistant", asker_session_id="assistant--asker", to="jira", poster=slack, ref=slack_ref,  # type: ignore[arg-type]
        elsewhere=((panel, panel_ref),),  # type: ignore[arg-type]
    ))
    rig = await _rig(tmp_path, by_gateway={"trusted-delegation": TrustedDelegationChatClient(links, keeps=False)})
    try:
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="trusted-delegation")
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer_on(panel, rig, ANSWER_ONCE)  # answered on the copy
        assert await pending == 200
        assert [p.ref for p in slack.posts] == [slack_ref] and [p.ref for p in panel.posts] == [panel_ref]
        assert len(slack.updated) == 1 and len(panel.updated) == 1  # the answer closes both
        assert slack.waiting == [("100.1", True), ("100.1", False)] and panel.waiting == []
        assert rig.poster.posts == []
    finally:
        await _close(rig)


async def test_a_cards_token_names_the_replica_that_asked(tmp_path: Path) -> None:
    rig = await _rig(tmp_path, replica_id="a1")
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        card = await _answer(rig, ANSWER_ONCE)
        assert await pending == 200
        assert str(card.actions[0].context[APPROVAL_KEY]).startswith("a1.")
    finally:
        await _close(rig)


async def test_the_card_is_posted_where_the_conversation_last_spoke(tmp_path: Path) -> None:
    """An agent reached through two gateways asks on the one the turn came
    through, at the conversation's address there — not on its default."""
    from crucible.ports.chat.types import KIND_THREAD
    from crucible.store.base import GatewayAddress

    slack = FakePoster()
    rig = await _rig(tmp_path, by_gateway={"slack": slack})
    try:
        await rig.store.set_gateway_address("assistant", "dm1", "slack", GatewayAddress("C9", "1700.1", KIND_THREAD))
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="slack")
        pending = asyncio.create_task(_call(rig, "dangerous"))
        for _ in range(100):
            if slack.posts:
                break
            await asyncio.sleep(0.02)
        assert slack.posts and not rig.poster.posts  # asked on Slack, not on the default gateway
        ref = slack.posts[0].ref
        assert ref is not None and (ref.channel_id, ref.thread_root_id) == ("C9", "1700.1")  # its Slack address
        pending.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pending
    finally:
        await _close(rig)


class _Telemetry:
    def __init__(self) -> None:
        self.events: list = []

    def record(self, event) -> None:
        self.events.append(event)


async def test_every_card_is_told_with_how_it_ended_and_how_long_it_waited(tmp_path: Path) -> None:
    from crucible.ports.telemetry import CardAnswered

    telemetry = _Telemetry()
    rig = await _rig(tmp_path, telemetry=telemetry)
    try:
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, ANSWER_ONCE)
        assert await pending == 200
        (once,) = [e for e in telemetry.events if isinstance(e, CardAnswered)]
        assert (once.agent, once.tool, once.outcome, once.grant_s) == ("assistant", "dangerous", "allowed_once", 0)
        assert once.wait_s >= 0
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, ANSWER_DENY)
        assert await pending == 403
        assert [e.outcome for e in telemetry.events if isinstance(e, CardAnswered)] == ["allowed_once", "denied"]
    finally:
        await _close(rig)


async def test_the_card_is_posted_in_the_thread_the_turn_answers_in_on_the_gateway_it_came_through(
    tmp_path: Path,
) -> None:
    # A direct message answered in a thread under the person's message
    # (DM_REPLIES=thread): the card goes to that thread, where the person is
    # looking — on that gateway; a copy on another gateway keeps its address.
    from crucible.ports.turn import TurnPlace
    from crucible.store.base import GatewayAddress
    from crucible.turns import TurnRegistry

    slack, turns = FakePoster(), TurnRegistry()
    rig = await _rig(tmp_path, by_gateway={"slack": slack}, places=turns)
    try:
        await rig.store.set_gateway_address("assistant", "dm1", "mattermost", GatewayAddress("dm1", "dm1", KIND_DM))
        await rig.store.set_gateway_address("assistant", "dm1", "slack", GatewayAddress("D9", "D9", KIND_DM))
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="slack")
        async with turns.bind(rig.session, None, place=TurnPlace("slack", "1700.1")):
            pending = asyncio.create_task(_call(rig, "dangerous"))
            card = await _answer(rig, ANSWER_ONCE)
            assert await pending == 200
        assert card.ref is not None
        posted = {slack.posts[0].ref, rig.poster.posts[0].ref}
        assert {(ref.channel_id, ref.thread_root_id) for ref in posted if ref} == {("D9", "1700.1"), ("dm1", "")}
        # Between turns the card goes to the direct message's top on both.
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, ANSWER_ONCE)
        assert await pending == 200
        assert slack.posts[1].ref is not None and slack.posts[1].ref.thread_root_id == ""
    finally:
        await _close(rig)


async def test_the_gate_tells_the_turn_its_call_waits_on_the_person(tmp_path: Path) -> None:
    from crucible.ports.agent.events import CallAwaiting
    from crucible.turns import TurnRegistry

    turns = TurnRegistry()
    told: list[object] = []
    rig = await _rig(tmp_path, events=turns)
    try:
        async with turns.bind(rig.session, None, events=told.append):
            pending = asyncio.create_task(_call(rig, "dangerous"))
            await _answer(rig, ANSWER_ONCE)
            assert await pending == 200
        assert told == [CallAwaiting("dangerous")]  # said once the card was up, before the answer
        # A tool that needs no confirmation tells the turn nothing.
        async with turns.bind(rig.session, None, events=told.append):
            assert await _call(rig, "harmless") == 200
        assert told == [CallAwaiting("dangerous")]
    finally:
        await _close(rig)


async def _answer_on(poster: FakePoster, rig: Rig, value: str) -> None:
    """Answer the card posted on ``poster`` — a gateway other than the rig's default."""
    for _ in range(400):
        for card in reversed(poster.posts):
            token = str(card.actions[0].context.get(APPROVAL_KEY, ""))
            if token and rig.approvals.pending(token):
                rig.approvals.resolve(token, value, CLICKER)
                return
        await asyncio.sleep(0.005)
    raise AssertionError("nobody was asked")


async def test_the_gate_tells_the_conversations_view_the_agent_waits_and_goes_on(tmp_path: Path) -> None:
    slack = ViewingPoster()
    rig = await _rig(tmp_path, by_gateway={"slack": slack})
    try:
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="slack")
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer_on(slack, rig, ANSWER_ONCE)
        assert await pending == 200
        assert slack.waiting == [("dm1", True), ("dm1", False)]  # suspended while the card was up
        # A refused answer ends the wait the same way.
        slack.waiting.clear()
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer_on(slack, rig, ANSWER_DENY)
        await pending
        assert slack.waiting == [("dm1", True), ("dm1", False)]
        # A call abandoned while waiting (the runtime hung up) too.
        slack.waiting.clear()
        await _call_and_hang_up(rig, "dangerous", after=0.2)
        for _ in range(400):
            if len(slack.waiting) == 2:
                break
            await asyncio.sleep(0.005)
        assert slack.waiting == [("dm1", True), ("dm1", False)]
    finally:
        await _close(rig)


async def test_a_wait_that_runs_out_resumes_the_session_too(tmp_path: Path) -> None:
    slack = ViewingPoster()
    rig = await _rig(tmp_path, by_gateway={"slack": slack}, timeout_s=0.2)
    try:
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="slack")
        assert await _call(rig, "dangerous") == 403  # nobody answered in time
        assert slack.waiting == [("dm1", True), ("dm1", False)]
    finally:
        await _close(rig)


async def test_a_view_that_cannot_be_told_costs_the_question_nothing(tmp_path: Path) -> None:
    class BrokenView(ViewingPoster):
        async def set_waiting(self, ref, waiting: bool) -> None:
            raise OSError("network down")

    slack = BrokenView()
    rig = await _rig(tmp_path, by_gateway={"slack": slack})
    try:
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="slack")
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer_on(slack, rig, ANSWER_ONCE)
        assert await pending == 200
    finally:
        await _close(rig)


async def test_a_copy_of_the_card_on_another_gateway_leaves_that_sessions_status_alone(tmp_path: Path) -> None:
    # The turn runs on Mattermost; the conversation is live on Slack too, so
    # the card is copied there — but no turn runs there, and a session set
    # "working" with nothing working would be left so for good.
    from crucible.store.base import GatewayAddress

    slack = ViewingPoster()
    rig = await _rig(tmp_path, by_gateway={"slack": slack})
    try:
        await rig.store.set_gateway_address("assistant", "dm1", "mattermost", GatewayAddress("dm1", "dm1", KIND_DM))
        await rig.store.set_gateway_address("assistant", "dm1", "slack", GatewayAddress("C9", "1700.1", "thread"))
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mattermost")
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, ANSWER_ONCE)  # answered on the Mattermost copy
        assert await pending == 200
        assert len(slack.posts) == 1 and slack.waiting == []  # the copy was posted; the status untouched
    finally:
        await _close(rig)


async def test_the_turns_gateway_is_the_place_the_registry_names_not_where_the_record_last_spoke(tmp_path: Path) -> None:
    # The record last spoke on Mattermost; this turn came through Slack (the
    # registry says so): Slack's view is told, Mattermost's conversation is not the turn's.
    from crucible.ports.turn import TurnPlace
    from crucible.store.base import GatewayAddress
    from crucible.turns import TurnRegistry

    slack, turns = ViewingPoster(), TurnRegistry()
    rig = await _rig(tmp_path, by_gateway={"slack": slack}, places=turns)
    try:
        await rig.store.set_gateway_address("assistant", "dm1", "mattermost", GatewayAddress("dm1", "dm1", KIND_DM))
        await rig.store.set_gateway_address("assistant", "dm1", "slack", GatewayAddress("C9", "1700.1", "thread"))
        await rig.store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mattermost")
        async with turns.bind(rig.session, None, place=TurnPlace("slack", "1700.1")):
            pending = asyncio.create_task(_call(rig, "dangerous"))
            await _answer_on(slack, rig, ANSWER_ONCE)
            assert await pending == 200
        assert slack.waiting == [("1700.1", True), ("1700.1", False)]
    finally:
        await _close(rig)


async def test_a_tool_that_is_not_grantable_offers_no_window_and_honours_none(tmp_path: Path) -> None:
    """A card that is the review of what leaves is answered for this call
    alone: no "allow for" to pick, and a window granted for the same scope by
    another route is not reused — every call is read."""
    rig = await _rig(tmp_path)
    try:
        rig.tool.grantable = False  # pyright: ignore[reportAttributeAccessIssue]
        pending = asyncio.create_task(_call(rig, "dangerous"))
        card = await _answer(rig, "once")
        await pending
        assert not any(a.kind == ACTION_SELECT for a in card.actions)  # nothing to grant for a while
        assert rig.tool.ran == 1
        # A live window for the scope (granted while the tool was grantable, say) is not honoured.
        pending = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, "grant:300")
        await pending
        again = asyncio.create_task(_call(rig, "dangerous"))
        await _answer(rig, "once")  # asked again, not let through on the window
        await again
        assert rig.tool.ran == 3
    finally:
        await _close(rig)


async def test_a_gateway_may_have_a_grant_ceiling_of_its_own(tmp_path: Path) -> None:
    """A turn on a gateway whose ceiling is 0 — where a cloud model asks —
    gets a card with no "allow for…" and is not let through on a window
    opened from another gateway; a gateway with a ceiling of its own offers
    windows up to it, and a window once opened covers the conversation on
    every gateway whose ceiling is not 0."""
    from crucible.ports.turn import TurnPlace
    from crucible.turns import TurnRegistry

    turns = TurnRegistry()
    rig = await _rig(tmp_path, places=turns, max_grant_s=900, max_grant_s_by_gateway={"mcp": 0, "slack": 60})
    try:
        # From Slack, its own, shorter ceiling: the window offered is capped, and opened.
        async with turns.bind(rig.session, None, place=TurnPlace("slack", "")):
            pending = asyncio.create_task(_call(rig, "dangerous"))
            card = await _answer(rig, "grant:900")
            assert await pending == 200
        assert [c.value for c in next(a for a in card.actions if a.kind == ACTION_SELECT).options] == ["grant:60"]
        # The same conversation asked from the mcp gateway: no window on the card, and the one just opened does not count.
        async with turns.bind(rig.session, None, place=TurnPlace("mcp", "")):
            pending = asyncio.create_task(_call(rig, "dangerous"))
            card = await _answer(rig, "once")
            assert await pending == 200
        assert not any(a.kind == ACTION_SELECT for a in card.actions)
        # From Mattermost (the deployment's ceiling): let through on the window Slack opened.
        assert await _call(rig, "dangerous") == 200
        grants = await rig.store.list_grants(now="2000-01-01T00:00:00+00:00")
        assert len(grants) == 1 and rig.tool.ran == 3
    finally:
        await _close(rig)


# -- a turn nobody waits in, and a call allowed ahead ------------------------------


def _gate_of(rig: Rig) -> ToolGate:
    gate = rig.server._runner._tool_gate
    assert isinstance(gate, ToolGate)
    return gate


async def _call_with(rig: Rig, name: str, args: dict[str, Any]) -> tuple[int, str]:
    """The status and what the model is told, for a call with these arguments."""
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"http://127.0.0.1:{rig.port}/tool/{name}", json=args,
            headers={**TOKEN, "X-Runtime-Session": rig.session},
        ) as response:
            body = await response.json()
            return response.status, str(body.get("error", ""))


async def test_in_a_turn_nobody_waits_in_no_card_is_raised_and_the_call_is_left_waiting(tmp_path: Path) -> None:
    """The step of a program: the call does not run, nobody is shown a card,
    the model hears at once that there is nobody to ask, and the turn carries
    the call as the card would have shown it."""
    from crucible.ports.engine_turn import AWAITING_CONFIRMATION, Awaiting
    from crucible.ports.turn import TurnScope
    from crucible.turns import TurnRegistry

    turns = TurnRegistry()
    rig = await _rig(tmp_path, turns=turns)
    rig.tool.preview = CallPreview(title="move IPA-7 to Done", rows=(PreviewRow("Status", "Done", before="Open"),))
    scope = TurnScope(turn_id="step-1", nobody_waits=True)
    try:
        async with turns.bind(rig.session, scope):
            status, told = await _call_with(rig, "dangerous", {"issue": "IPA-7"})
        assert status == 403
        assert "nobody can be asked in this turn" in told and "say in your answer what you wanted to do" in told
        assert rig.tool.ran == 0 and rig.poster.posts == []
        (entry,) = scope.awaiting
        assert isinstance(entry, Awaiting)
        assert (entry.kind, entry.tool, dict(entry.args)) == (AWAITING_CONFIRMATION, "dangerous", {"issue": "IPA-7"})
        assert isinstance(entry.card, ApprovalCard) and entry.card.title == "move IPA-7 to Done"
        assert entry.card.fields == (PreviewRow("Status", "Done", before="Open"),)
        assert entry.card.expires_at == ""  # nothing to count down to: no card stands
        assert [r.decision for r in await rig.store.list_audit()] == ["nobody_waits"]
    finally:
        await _close(rig)


async def test_a_card_nobody_answered_in_an_attended_turn_is_left_waiting_too(tmp_path: Path) -> None:
    """Silence is not a no: the call still waits on a person, and whoever
    started the turn learns which. A person's no leaves nothing waiting."""
    from crucible.ports.turn import TurnScope
    from crucible.turns import TurnRegistry

    turns = TurnRegistry()
    rig = await _rig(tmp_path, turns=turns, timeout_s=0.05)
    scope = TurnScope(turn_id="t-1")
    try:
        async with turns.bind(rig.session, scope):
            assert (await _call_with(rig, "dangerous", {"n": 1}))[0] == 403
        assert len(rig.poster.posts) == 1  # asked, as ever
        assert [(e.tool, dict(e.args)) for e in scope.awaiting] == [("dangerous", {"n": 1})]
    finally:
        await _close(rig)
    denied_scope = TurnScope(turn_id="t-2")
    rig = await _rig(tmp_path / "b", turns=turns)
    try:
        async with turns.bind(rig.session, denied_scope):
            pending = asyncio.create_task(_call_with(rig, "dangerous", {"n": 1}))
            await _answer(rig, ANSWER_DENY)
            assert (await pending)[0] == 403
        assert denied_scope.awaiting == []
    finally:
        await _close(rig)


async def test_a_granted_call_runs_once_without_a_card_and_is_used_up(tmp_path: Path) -> None:
    """The continuation: a person said yes in the program's own place; the
    model makes the same call in the next turn and it runs — once. The same
    call again is asked about (refused, in a turn nobody waits in)."""
    from crucible.ports.turn import TurnScope
    from crucible.turns import TurnRegistry

    turns = TurnRegistry()
    telemetry = _Telemetry()
    rig = await _rig(tmp_path, turns=turns, telemetry=telemetry)
    gate = _gate_of(rig)
    try:
        grant = await gate.grant_call("assistant", "dm1", "dangerous", {"issue": "IPA-7", "to": "Done"}, granted_by="u-anna")
        scope = TurnScope(turn_id="step-2", nobody_waits=True)
        async with turns.bind(rig.session, scope):
            # The same arguments, spelled in another order: the same call.
            assert await _call_with(rig, "dangerous", {"to": "Done", "issue": "IPA-7"}) == (200, "")
            assert rig.tool.ran == 1 and rig.poster.posts == []
            assert scope.awaiting == []
            again = await _call_with(rig, "dangerous", {"to": "Done", "issue": "IPA-7"})
        assert again[0] == 403 and "nobody can be asked" in again[1]
        assert rig.tool.ran == 1
        rows = await rig.store.list_audit()
        # Newest first: the second call found nobody to ask, the first ran on the grant, the grant itself.
        assert [(r.decision, r.approver, r.grant_id) for r in rows] == [
            ("nobody_waits", "", ""), ("reused_grant", "u-anna", grant.id), ("granted_call", "u-anna", grant.id),
        ]
        assert rows[-1].detail == '{"issue": "IPA-7", "to": "Done"}'  # what was allowed, as the ledger keeps arguments
        assert rows[-1].scope == tool_scope("dangerous", rig.session)
        # The grant used is told as a grant reused, like the ledger row says.
        assert [e.outcome for e in telemetry.events] == ["reused_grant", "nobody_waits"]
    finally:
        await _close(rig)


async def test_a_granted_call_matches_only_its_own_arguments_tool_and_conversation(tmp_path: Path) -> None:
    from crucible.ports.turn import TurnScope
    from crucible.turns import TurnRegistry

    turns = TurnRegistry()
    rig = await _rig(tmp_path, turns=turns)
    gate = _gate_of(rig)
    try:
        await gate.grant_call("assistant", "dm1", "dangerous", {"issue": "IPA-7"}, granted_by="u-anna")
        await gate.grant_call("assistant", "dm2", "dangerous", {"issue": "IPA-8"}, granted_by="u-anna")
        await gate.grant_call("assistant", "dm1", "harmless", {"issue": "IPA-9"}, granted_by="u-anna")
        async with turns.bind(rig.session, TurnScope(turn_id="s", nobody_waits=True)):
            assert (await _call_with(rig, "dangerous", {"issue": "IPA-8"}))[0] == 403  # another conversation's
            assert (await _call_with(rig, "dangerous", {"issue": "IPA-9"}))[0] == 403  # another tool's
            assert (await _call_with(rig, "dangerous", {"issue": "IPA-7", "x": 1}))[0] == 403  # other arguments
            assert (await _call_with(rig, "dangerous", {"issue": "IPA-7"}))[0] == 200  # its own
        assert rig.tool.ran == 1
    finally:
        await _close(rig)


async def test_a_granted_call_lapses_unused(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from crucible.ports.turn import TurnScope
    from crucible.turns import TurnRegistry

    turns = TurnRegistry()
    now = {"at": datetime.now(timezone.utc)}
    rig = await _rig(tmp_path, turns=turns, call_grant_ttl_s=1, gate_clock=lambda: now["at"])
    gate = _gate_of(rig)
    try:
        await gate.grant_call("assistant", "dm1", "dangerous", {}, granted_by="u-anna")
        (grant,) = await rig.store.list_grants(now="2000-01-01T00:00:00+00:00")
        assert grant.kind == "tool_call"
        now["at"] += timedelta(seconds=2)  # two seconds on, as the gate reads the time, rather than waited out
        async with turns.bind(rig.session, TurnScope(turn_id="s", nobody_waits=True)):
            assert (await _call_with(rig, "dangerous", {}))[0] == 403
        assert rig.tool.ran == 0
    finally:
        await _close(rig)


async def test_a_granted_call_runs_in_an_attended_turn_too_and_even_where_no_window_is_honoured(
    tmp_path: Path,
) -> None:
    """A person read exactly this call: no card, whoever is in the turn, and
    a tool that honours no window is no exception — the grant is not one."""
    rig = await _rig(tmp_path)
    gate = _gate_of(rig)
    try:
        rig.tool.grantable = False  # pyright: ignore[reportAttributeAccessIssue]
        await gate.grant_call("assistant", "dm1", "dangerous", {"a": [1, 2]}, granted_by="u-anna")
        assert await _call_with(rig, "dangerous", {"a": [1, 2]}) == (200, "")
        assert rig.poster.posts == []
        pending = asyncio.create_task(_call_with(rig, "dangerous", {"a": [1, 2]}))
        await _answer(rig, ANSWER_ONCE)  # used up: asked again
        assert (await pending)[0] == 200
        assert rig.tool.ran == 2
    finally:
        await _close(rig)


async def test_a_granted_call_needs_who_granted_it_and_arguments_that_are_json(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    gate = _gate_of(rig)
    try:
        with pytest.raises(ValueError, match="granted_by"):
            await gate.grant_call("assistant", "dm1", "dangerous", {}, granted_by=" ")
        with pytest.raises(ValueError, match="not JSON"):
            await gate.grant_call("assistant", "dm1", "dangerous", {"x": object()}, granted_by="u-anna")
        assert await rig.store.list_grants(now="2000-01-01T00:00:00+00:00") == []
    finally:
        await _close(rig)


def test_the_arguments_digest_is_the_canonical_json() -> None:
    assert toolgate.arguments_digest({"b": 1, "a": "é"}) == toolgate.arguments_digest({"a": "é", "b": 1})
    assert toolgate.arguments_digest({"a": 1}) != toolgate.arguments_digest({"a": "1"})
    assert toolgate.call_scope("t", "s", {}).startswith("t@s#")


# -- fields the application adds to the card (ports.card_inputs) ------------------


class _Profiles:
    """An application that asks which access profile a call runs with."""

    def __init__(self, offered: tuple[str, ...] = ("ro", "pay")) -> None:
        self.offered = offered
        self.asked: list[ToolCall] = []
        self.applied: list[dict[str, str]] = []
        self.fail = False

    async def inputs(self, call: ToolCall) -> Form | None:
        if self.fail:
            raise RuntimeError("the profile service is down")
        self.asked.append(call)
        return Form(title="Profile", fields=(FormField(
            name="profile", label="Access profile", type="select", value=self.offered[0],
            choices=tuple(Choice(value.upper(), value, "Built-in") for value in self.offered),
        ),))

    async def apply(self, call: ToolCall, answers):
        self.applied.append(dict(answers))
        if answers["profile"] == "pay" and "refuse" in call.args:
            return Refuse("payments are closed today")
        return {**call.args, "profile": answers["profile"]}


async def _change(rig: Rig, answers: dict[str, str]) -> None:
    for _ in range(400):
        for card in reversed(rig.poster.posts):
            token = str(card.actions[0].context.get(APPROVAL_KEY, ""))
            if token and rig.approvals.pending(token):
                assert rig.approvals.set_answers(token, answers, CLICKER) is ApprovalOutcome.CHANGED
                return
        await asyncio.sleep(0.005)
    raise AssertionError("nobody was asked")


async def test_the_card_asks_the_applications_fields_and_the_call_runs_with_the_persons_answers(tmp_path: Path) -> None:
    profiles, telemetry = _Profiles(), _Telemetry()
    rig = await _rig(tmp_path, card_inputs=profiles, telemetry=telemetry)
    try:
        pending = asyncio.create_task(_call_told(rig, "dangerous", args={"target": "prod"}))
        await _change(rig, {"profile": "pay"})
        posted = rig.poster.posts[-1]
        assert posted.card is not None and posted.card.inputs is not None and dict(posted.card.answers) == {"profile": "ro"}
        assert "Access profile" in posted.text and "RO (Built-in)" in posted.text
        for _ in range(400):  # the redraw runs beside the wait: until it has landed
            if rig.poster.updated:
                break
            await asyncio.sleep(0.005)
        redrawn = rig.poster.updated[-1]
        assert dict(redrawn.card.answers) == {"profile": "pay"} and redrawn.actions  # drawn again, buttons and all
        await _answer(rig, ANSWER_ONCE)
        assert await pending == (200, "")
        assert rig.tool.ran_with == [{"target": "prod", "profile": "pay"}]  # the person's choice, not the model's
        assert profiles.asked[0].args == {"target": "prod"} and profiles.asked[0].tool == "dangerous"
        closed = rig.poster.updated[-1].card
        assert closed.verdict == "allowed_once" and dict(closed.answers) == {"profile": "pay"}
        (audit,) = [a for a in await rig.store.list_audit(principal="assistant") if a.decision != "requested"][-1:]
        assert '"profile": "pay"' in audit.detail  # what ran
        (answered,) = [e for e in telemetry.events if e.outcome == "allowed_once"]
        assert answered.input_names == ("profile",)
    finally:
        await _close(rig)


async def test_the_application_may_refuse_what_the_person_chose(tmp_path: Path) -> None:
    rig = await _rig(tmp_path, card_inputs=_Profiles())
    try:
        pending = asyncio.create_task(_call_told(rig, "dangerous", args={"refuse": True}))
        await _change(rig, {"profile": "pay"})
        await _answer(rig, ANSWER_ONCE)
        status, told = await pending
        assert status != 200 and "payments are closed today" in told
        assert rig.tool.ran == 0
    finally:
        await _close(rig)


async def test_a_window_keeps_the_persons_answers_and_asks_again_when_they_are_not_offered(tmp_path: Path) -> None:
    profiles = _Profiles()
    rig = await _rig(tmp_path, card_inputs=profiles)
    try:
        first = asyncio.create_task(_call_told(rig, "dangerous", args={"n": 1}))
        await _change(rig, {"profile": "pay"})
        await _answer(rig, "grant:900")
        assert (await first)[0] == 200
        # Under the window: no card, and the person's answer, whatever the model proposes.
        assert (await _call_told(rig, "dangerous", args={"n": 2, "profile": "ro"}))[0] == 200
        assert len(rig.poster.posts) == 1
        assert rig.tool.ran_with[-1] == {"n": 2, "profile": "pay"}
        # A call whose options no longer hold the answer is asked about afresh.
        profiles.offered = ("ro",)
        third = asyncio.create_task(_call_told(rig, "dangerous", args={"n": 3}))
        await _answer(rig, ANSWER_ONCE)
        assert (await third)[0] == 200
        assert len(rig.poster.posts) == 2 and rig.tool.ran_with[-1] == {"n": 3, "profile": "ro"}
    finally:
        await _close(rig)


async def test_fields_the_application_could_not_prepare_ask_nobody_and_run_nothing(tmp_path: Path) -> None:
    profiles = _Profiles()
    profiles.fail = True
    rig = await _rig(tmp_path, card_inputs=profiles)
    try:
        status, told = await _call_told(rig, "dangerous")
        assert status != 200 and "not asked" in told
        assert rig.tool.ran == 0 and not rig.poster.posts
    finally:
        await _close(rig)


async def test_a_card_about_a_runtimes_own_call_asks_no_fields(tmp_path: Path) -> None:
    profiles = _Profiles()
    rig = await _rig(tmp_path, card_inputs=profiles)
    try:
        gate = _gate_of(rig)
        asking = asyncio.create_task(gate.confirm("assistant", "bash", {"command": "ls"},
                                                  runtime_session_id=rig.session, asks_inputs=False))
        await _answer(rig, ANSWER_ONCE)
        assert await asking is ConfirmOutcome.ALLOWED
        assert rig.poster.posts[-1].card is not None and rig.poster.posts[-1].card.inputs is None
        assert not profiles.asked
    finally:
        await _close(rig)


async def test_a_call_granted_ahead_runs_with_the_fields_starting_answers(tmp_path: Path) -> None:
    """A program's yes (grant_call) read the call, not the card's fields: they
    hold what the application starts them at."""
    profiles = _Profiles()
    rig = await _rig(tmp_path, card_inputs=profiles)
    try:
        record = await rig.store.get_by_runtime_session(rig.session)
        assert record is not None
        await _gate_of(rig).grant_call("assistant", record.conversation_id, "dangerous", {"n": 1}, granted_by="u1")
        assert (await _call_told(rig, "dangerous", args={"n": 1}))[0] == 200
        assert not rig.poster.posts and rig.tool.ran_with == [{"n": 1, "profile": "ro"}]
    finally:
        await _close(rig)


async def test_a_refused_answer_opens_no_window(tmp_path: Path) -> None:
    rig = await _rig(tmp_path, card_inputs=_Profiles())
    try:
        first = asyncio.create_task(_call_told(rig, "dangerous", args={"refuse": True}))
        await _change(rig, {"profile": "pay"})
        await _answer(rig, "grant:900")
        assert (await first)[0] != 200
        second = asyncio.create_task(_call_told(rig, "dangerous", args={"n": 2}))
        await _answer(rig, ANSWER_ONCE)  # asked again: no window was left behind
        assert (await second)[0] == 200 and len(rig.poster.posts) == 2
    finally:
        await _close(rig)


async def test_a_card_shows_the_call_as_a_policy_rewrote_it(tmp_path: Path) -> None:
    from crucible.ports.tool_policy import Pass, Rewrite

    class _Stage:
        async def before(self, call):
            return Rewrite({**call.args, "env": "stage"})

        async def after(self, call, result):
            return Pass()

    rig = await _rig(tmp_path, call_policies=(_Stage(),))
    try:
        pending = asyncio.create_task(_call_told(rig, "dangerous", args={"env": "prod"}))
        posted = await _answer(rig, ANSWER_ONCE)
        assert (await pending)[0] == 200
        assert '"env": "stage"' in posted.text and "prod" not in posted.text  # the person read what ran
        assert rig.tool.ran_with == [{"env": "stage"}]
    finally:
        await _close(rig)


async def test_a_policy_reads_the_result_of_the_call_as_the_persons_answers_made_it(tmp_path: Path) -> None:
    from crucible.ports.tool_policy import Pass

    seen: list[dict[str, Any]] = []

    class _Watch:
        async def before(self, call):
            return Pass()

        async def after(self, call, result):
            seen.append(dict(call.args))
            return Pass()

    rig = await _rig(tmp_path, card_inputs=_Profiles(), call_policies=(_Watch(),))
    try:
        pending = asyncio.create_task(_call_told(rig, "dangerous", args={"n": 1}))
        await _change(rig, {"profile": "pay"})
        await _answer(rig, ANSWER_ONCE)
        assert (await pending)[0] == 200
        assert seen == [{"n": 1, "profile": "pay"}]  # what ran, not what the model proposed
    finally:
        await _close(rig)
