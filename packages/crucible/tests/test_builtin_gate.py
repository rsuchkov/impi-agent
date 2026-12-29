# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A built-in call of the runtime's put to a person: the card drawn from what the
runtime said of the call (``builtin_preview``), the engine's gate behind the
port (``BuiltinCallGate``) — the same card, windows and audit as a typed
tool's — and the tool server's confirm route the runtime's tool extension
holds such a call at."""

import asyncio
from pathlib import Path

import aiohttp

from crucible.approvals import ANSWER_DENY, ANSWER_ONCE, APPROVAL_KEY, PendingApprovals
from crucible.interactions.builtin_gate import (
    UNSHOWN_FILE_ROW,
    WRITTEN_HEAD_LINES,
    BuiltinCallGate,
    builtin_preview,
)
from crucible.interactions.toolgate import ToolGate, tool_scope
from crucible.ports.agent.confirmation import BuiltinCall, ConfirmOutcome, FileChange
from crucible.ports.chat.types import KIND_DM, PreviewRow
from crucible.store.base import KIND_TOOL, ApprovalGrant
from crucible.store.sql import SqlStore, sqlite_url
from crucible.tools.registry import ToolRegistry
from crucible.tools.runner import DECLINED_ERROR, ToolRunner
from crucible.tools.server import ToolServer, described_call
from tests.test_tool_gate import (
    CLICKER,
    FakeClock,
    FakeDirectory,
    FakePoster,
    FakePresence,
)

TOKEN = {"X-Tool-Token": "secret-tok"}
BOUND_S = 10.0


# --- the card ---------------------------------------------------------------------------


def test_a_change_is_a_diff_under_the_files_it_touches() -> None:
    preview = builtin_preview(BuiltinCall(
        tool="Edit", kind="edit", title="Edit a.txt", locations=("a.txt",),
        changes=(FileChange("a.txt", "one\ntwo\n", "one\nthree\n"), FileChange("b.txt", "x", "y")),
    ))
    assert preview is not None
    assert (preview.title, preview.rows, preview.block_label, preview.block_language) == (
        "Edit a.txt", (PreviewRow("File", "a.txt"), PreviewRow("File", "b.txt")), "Changes", "diff",
    )
    assert "--- a/a.txt\n+++ b/a.txt" in preview.block and "-two\n+three" in preview.block
    assert "-x\n+y" in preview.block
    # Without the runtime's own title, the engine's.
    one = builtin_preview(BuiltinCall(tool="edit", changes=(FileChange("a.txt", "a", "b"),)))
    assert one is not None and one.title == "Change a file"


def test_a_file_written_whole_is_its_path_and_its_beginning() -> None:
    short = builtin_preview(BuiltinCall(tool="write", changes=(FileChange("n.txt", None, "hello\n"),)))
    assert short is not None
    assert (short.title, short.rows, short.block_label, short.block) == (
        "Write a file", (PreviewRow("File", "n.txt"),), "Content", "hello",
    )
    long = builtin_preview(BuiltinCall(tool="write", changes=(FileChange("n.txt", None, "".join(f"{n}\n" for n in range(100))),)))
    assert long is not None and long.block_label == "Content, its beginning"
    assert long.block.splitlines() == [str(n) for n in range(WRITTEN_HEAD_LINES)]


def test_a_command_is_the_line_it_runs_and_anything_else_its_arguments() -> None:
    command = builtin_preview(BuiltinCall(tool="bash", args={"command": "rm -rf build"}, command="rm -rf build"))
    assert command is not None
    assert (command.title, command.block_label, command.block, command.block_language, command.danger) == (
        "Run a command", "Command", "rm -rf build", "shell", True,
    )
    other = builtin_preview(BuiltinCall(tool="WebFetch", args={"url": "https://x"}, title="Fetch https://x"))
    assert other is not None
    assert (other.title, other.block_label, other.block_language) == ("Fetch https://x", "Arguments", "json")
    assert '"url": "https://x"' in other.block
    # Nothing beyond the arguments: the card shows them as they are.
    assert builtin_preview(BuiltinCall(tool="grep", args={"pattern": "x"})) is None


def test_every_file_a_change_names_is_listed_and_one_with_no_diff_is_marked() -> None:
    # The adapter showed the change to one file; the call names two more — a
    # file too large to diff, the source of a move — which the card lists as
    # files whose change it does not show, under a danger marker.
    preview = builtin_preview(BuiltinCall(
        tool="apply_patch", kind="edit", title="Edit files", locations=("/w/a.txt", "/w/big.bin", "/w/old.txt"),
        changes=(FileChange("/w/a.txt", "x\n", "y\n"),),
    ))
    assert preview is not None and preview.danger is True
    assert preview.rows == (
        PreviewRow("File", "/w/a.txt"), PreviewRow(UNSHOWN_FILE_ROW, "/w/big.bin"), PreviewRow(UNSHOWN_FILE_ROW, "/w/old.txt"),
    )
    assert "-x\n+y" in preview.block
    # Every change shown: no marker.
    shown = builtin_preview(BuiltinCall(tool="apply_patch", kind="edit", locations=("/w/a.txt",), changes=(FileChange("/w/a.txt", "x", "y"),)))
    assert shown is not None and shown.danger is False and shown.title == "Change a file"
    # No change shown at all — a delete too large to diff — is still a change
    # to the file, with the arguments to read.
    unshown = builtin_preview(BuiltinCall(tool="apply_patch", kind="delete", locations=("/w/big.bin",), args={"p": 1}))
    assert unshown is not None
    assert (unshown.title, unshown.rows, unshown.danger, unshown.block_label) == (
        "Change a file", (PreviewRow(UNSHOWN_FILE_ROW, "/w/big.bin"),), True, "Arguments",
    )
    # A file written whole beside a file not shown is a change of two files.
    beside = builtin_preview(BuiltinCall(tool="apply_patch", kind="move", locations=("/w/old.txt", "/w/new.txt"),
                                         changes=(FileChange("/w/new.txt", "", ""),)))
    assert beside is not None and beside.title == "Change 2 files" and beside.danger is True
    assert beside.block == "# /w/new.txt: its text unchanged"


def test_an_edit_of_every_occurrence_says_so() -> None:
    preview = builtin_preview(BuiltinCall(tool="Edit", kind="edit", changes=(FileChange("a.txt", "x", "y", every_occurrence=True),)))
    assert preview is not None and PreviewRow("Replaces", "every occurrence") in preview.rows
    once = builtin_preview(BuiltinCall(tool="Edit", kind="edit", changes=(FileChange("a.txt", "x", "y"),)))
    assert once is not None and all(row.label != "Replaces" for row in once.rows)


def test_what_the_extension_sends_is_read_by_shape_and_the_rest_left_out() -> None:
    call = described_call("edit", {
        "args": {"path": "a.txt"}, "locations": ["a.txt", 3, ""], "command": 5,
        "changes": [{"path": "a.txt", "old": "x", "new": "y"}, {"path": "b.txt", "old": None, "new": "z"}, {"path": 1}],
    })
    assert call == BuiltinCall(
        tool="edit", args={"path": "a.txt"}, locations=("a.txt",),
        changes=(FileChange("a.txt", "x", "y"), FileChange("b.txt", None, "z")),
    )
    assert described_call("bash", ["not", "a", "mapping"]) == BuiltinCall(tool="bash")


# --- the gate behind the port, through the confirm route ------------------------------


class _Rig:
    def __init__(self, server: ToolServer, store: SqlStore, poster: FakePoster, approvals: PendingApprovals,
                 clock: FakeClock, session: str) -> None:
        self.server, self.store, self.poster, self.approvals, self.clock, self.session = (
            server, store, poster, approvals, clock, session,
        )


def _cards_but_on_mcp(agent: str, gateway: str) -> bool:
    return gateway != "mcp"


async def _rig(tmp_path: Path, *, wired: bool = True, cardless_gateway: bool = False) -> _Rig:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    # The conversation on a gateway that carries no card, when asked for.
    record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mcp" if cardless_gateway else "")
    poster, approvals, clock = FakePoster(), PendingApprovals(), FakeClock()
    gate = ToolGate(FakePresence(poster), store, store, approvals, callback_url="http://engine/interact", timeout_s=5.0)  # type: ignore[arg-type]
    server = ToolServer(
        ToolRunner(
            ToolRegistry(()), directory=FakeDirectory(), admins={}, allowlists={"assistant": frozenset()},  # type: ignore[arg-type]
            builtin_confirmation=BuiltinCallGate(gate, carries_cards=_cards_but_on_mcp) if wired else None,
            builtins_to_confirm={"assistant": frozenset({"bash", "edit"})}, clock=clock,
        ),
        tokens={"secret-tok": "assistant"}, port=0,
    )
    await server.start()
    return _Rig(server, store, poster, approvals, clock, record.runtime_session_id)


async def _ask(rig: _Rig, name: str, body: dict, *, headers: dict[str, str] | None = None) -> tuple[int, str]:
    async with aiohttp.ClientSession() as http:
        async with http.post(
            f"http://127.0.0.1:{rig.server.port}/confirm/{name}", json=body,
            headers=headers if headers is not None else {**TOKEN, "X-Runtime-Session": rig.session},
        ) as response:
            answer = await response.json()
            return response.status, str(answer.get("error", ""))


async def _answer(rig: _Rig, value: str) -> None:
    for _ in range(400):
        for card in reversed(rig.poster.posts):
            token = str(card.actions[0].context.get(APPROVAL_KEY, ""))
            if token and rig.approvals.pending(token):
                rig.approvals.resolve(token, value, CLICKER)
                return
        await asyncio.sleep(0.005)
    raise AssertionError("nobody was asked")


async def _close(rig: _Rig) -> None:
    await rig.server.stop()
    await rig.store.close()


_RM = {"args": {"command": "rm -rf build"}, "locations": [], "changes": [], "command": "rm -rf build"}


async def test_a_built_in_call_waits_on_the_card_a_yes_lets_it_run_a_no_does_not(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    try:
        async with asyncio.timeout(BOUND_S):
            pending = asyncio.create_task(_ask(rig, "bash", _RM))
            await _answer(rig, ANSWER_ONCE)
            assert await pending == (200, "")
            pending = asyncio.create_task(_ask(rig, "bash", _RM))
            await _answer(rig, ANSWER_DENY)
            assert await pending == (403, DECLINED_ERROR)
    finally:
        await _close(rig)
    card = rig.poster.posts[0].card
    assert card is not None
    assert (card.headline, card.tool, card.block, card.block_language, card.danger) == (
        "wants to run bash.", "bash", "rm -rf build", "shell", True,
    )
    # The turn's clock stood while the person read each card.
    assert rig.clock.events == [("enter", rig.session), ("exit", rig.session)] * 2
    audit = await rig.store.list_audit()
    assert {row.scope for row in audit} == {tool_scope("bash", rig.session)} and {row.kind for row in audit} == {KIND_TOOL}


async def test_a_window_on_a_built_in_lets_the_next_call_run_unasked(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    try:
        async with asyncio.timeout(BOUND_S):
            pending = asyncio.create_task(_ask(rig, "edit", {"changes": [{"path": "a.txt", "old": "x", "new": "y"}]}))
            await _answer(rig, "grant:900")
            assert await pending == (200, "")
            assert await _ask(rig, "edit", {"changes": [{"path": "b.txt", "old": "x", "new": "y"}]}) == (200, "")
    finally:
        await _close(rig)
    assert len(rig.poster.posts) == 1
    assert [row.decision for row in await rig.store.list_audit()] == ["reused_grant", "approved_grant"]


async def test_only_a_built_in_the_profile_asks_about_is_asked_and_only_with_somebody_to_ask(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    (tmp_path / "unwired").mkdir()
    unwired = await _rig(tmp_path / "unwired", wired=False)
    try:
        async with asyncio.timeout(BOUND_S):
            assert await _ask(rig, "write", _RM) == (403, "forbidden")
            assert await _ask(rig, "bash", _RM, headers={"X-Runtime-Session": rig.session}) == (401, "unauthorized")
            assert await _ask(unwired, "bash", _RM) == (403, "cannot be confirmed here")
    finally:
        await _close(rig)
        await _close(unwired)
    assert rig.poster.posts == [] and unwired.poster.posts == []


async def test_a_conversation_whose_gateway_carries_no_card_is_refused_before_any_window(tmp_path: Path) -> None:
    rig = await _rig(tmp_path, cardless_gateway=True)
    try:
        async with asyncio.timeout(BOUND_S):
            # A window on the tool in the conversation, opened elsewhere: not
            # honoured where no card could have been put.
            await rig.store.create_grant(ApprovalGrant(
                id="g1", kind=KIND_TOOL, principal="assistant", scope=tool_scope("bash", rig.session), granted_by=CLICKER,
                granted_at="2026-01-01T00:00:00+00:00", expires_at="2999-01-01T00:00:00+00:00",
            ))
            status, error = await _ask(rig, "bash", _RM)
            assert status == 403 and error.startswith("cannot be confirmed here: there is nobody to ask")
    finally:
        await _close(rig)
    assert rig.poster.posts == [] and await rig.store.list_audit() == []


async def test_a_caller_that_hangs_up_withdraws_the_card(tmp_path: Path) -> None:
    rig = await _rig(tmp_path)
    try:
        async with asyncio.timeout(BOUND_S):
            pending = asyncio.create_task(_ask(rig, "bash", _RM))
            while not rig.poster.posts:
                await asyncio.sleep(0.01)
            pending.cancel()
            for _ in range(400):
                if rig.poster.updated:
                    break
                await asyncio.sleep(0.01)
    finally:
        await _close(rig)
    assert rig.poster.updated[-1].card.verdict == "withdrawn"
    assert [row.decision for row in await rig.store.list_audit()] == ["abandoned"]


async def test_the_gate_behind_the_port_answers_in_the_ports_words(tmp_path: Path) -> None:
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    try:
        gate = BuiltinCallGate(ToolGate(FakePresence(FakePoster()), store, store, PendingApprovals()))  # type: ignore[arg-type]
        async with asyncio.timeout(BOUND_S):
            # A conversation the store does not know: nowhere to ask.
            outcome = await gate.confirm("assistant", BuiltinCall(tool="bash", command="ls"), runtime_session_id="nobody")
    finally:
        await store.close()
    assert outcome is ConfirmOutcome.NO_APPROVER


async def test_a_runtime_asking_from_a_cardless_gateway_is_refused_before_the_gate(tmp_path: Path) -> None:
    """What an ACP session asks goes to the port directly, past the runner: the
    gateway rule lives in the port, so it holds for every runtime — and holds
    before a window opened in the conversation is read."""
    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    poster = FakePoster()
    try:
        record, _ = await store.get_or_create("assistant", "dm1", "dm1", KIND_DM, gateway="mcp")
        await store.create_grant(ApprovalGrant(
            id="g1", kind=KIND_TOOL, principal="assistant", scope=tool_scope("Bash", record.runtime_session_id),
            granted_by=CLICKER, granted_at="2026-01-01T00:00:00+00:00", expires_at="2999-01-01T00:00:00+00:00",
        ))
        tool_gate = ToolGate(FakePresence(poster), store, store, PendingApprovals())  # type: ignore[arg-type]
        gate = BuiltinCallGate(tool_gate, carries_cards=_cards_but_on_mcp)
        async with asyncio.timeout(BOUND_S):
            outcome = await gate.confirm(
                "assistant", BuiltinCall(tool="Bash", command="rm -rf build"), runtime_session_id=record.runtime_session_id,
            )
            audit = await store.list_audit()
    finally:
        await store.close()
    assert outcome is ConfirmOutcome.NO_APPROVER and poster.posts == [] and audit == []


def test_the_wiring_keeps_what_each_profile_asks_about_for_the_runner_across_a_reload(tmp_path: Path) -> None:
    import dataclasses

    from crucible.ports.agent import AgentSpec
    from tests.test_tool_gate import _wiring

    wiring = _wiring(tmp_path)
    spec = AgentSpec(name="assistant", display_name="A", role="r", description="", profile_dir=tmp_path,
                     tools=("bash", "edit"), builtins_to_confirm=("bash",))
    wiring.enroll(spec, None, gateway="mattermost")
    assert wiring.builtins_to_confirm == {"assistant": frozenset({"bash"})}
    runner = wiring.build_runner(directory=FakeDirectory(), interaction_svc=None, dotenv_path=str(tmp_path / ".env"))  # type: ignore[arg-type]
    assert runner is not None
    # A reload re-reads the profile; the runner holds the same mapping.
    wiring.profile_env(dataclasses.replace(spec, builtins_to_confirm=("bash", "edit")))
    assert runner._builtins_to_confirm["assistant"] == frozenset({"bash", "edit"})
