# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""BuiltinCallGate: the concrete ``BuiltinConfirmation`` port, over the ToolGate.

A built-in tool of the runtime's that the profile asks about
(``AgentSpec.builtins_to_confirm``) is asked about the way a typed tool that declares a
confirmation is: the same card in the conversation, addressed to the same
people, with the same "allow for a while" windows on the tool in that
conversation, the same audit, the same "nobody waits" — so this is the gate,
handed a call the runtime described rather than one a tool did. What it adds
is the card's preview, drawn from the description (``builtin_preview``): a
change to a file as a diff, a command as the line it runs, a file written
whole as its path and its beginning, anything else as its arguments — and
every file a call that changes files names, the ones whose change the runtime
did not show marked as such.

The tool is named on the card, and its window kept, by the name the runtime
reports the call by — the name a person watching the turn sees it run under.

And it is asked only where a card can be answered: a conversation whose
gateway carries no card (``carries_cards`` says, by the agent and the gateway
the turn runs on) is nobody to ask — checked before the gate, so a window
opened in that conversation cannot let the call through unasked. The same
rule a typed tool that must be confirmed is held to, for every runtime.
"""

import dataclasses
import difflib
import json
import logging
from collections.abc import Callable

from crucible.interactions.toolgate import ToolGate
from crucible.ports.agent.confirmation import BuiltinCall, ConfirmOutcome, FileChange
from crucible.ports.agent.events import TOOL_KIND_DELETE, TOOL_KIND_EDIT, TOOL_KIND_MOVE
from crucible.ports.chat.types import CallPreview, PreviewRow

# How much of a file written whole the card shows: its first lines, up to so
# many characters — enough to see what it is, the path saying where.
WRITTEN_HEAD_LINES = 40
WRITTEN_HEAD_CHARS = 3000
# The kinds of call that change files (``TOOL_KIND_*``): one of them names the
# files it changes even where it shows no change to them.
CHANGING_KINDS = frozenset({TOOL_KIND_EDIT, TOOL_KIND_DELETE, TOOL_KIND_MOVE})
# The card's rows for a file: one whose change it shows, and one the call
# names and may change but whose change the runtime did not show (too large,
# a diff it could not read, the source of a move) — marked so nobody takes
# the diff for all of it.
FILE_ROW = "File"
UNSHOWN_FILE_ROW = "File, no diff shown"


logger = logging.getLogger(__name__)


class BuiltinCallGate:
    def __init__(self, gate: ToolGate, *, carries_cards: Callable[[str, str], bool] | None = None) -> None:
        # carries_cards(agent, gateway): whether a card can be put up and
        # answered there; None: everywhere the gate itself can post.
        self._gate = gate
        self._carries_cards = carries_cards

    async def confirm(self, agent: str, call: BuiltinCall, *, runtime_session_id: str) -> ConfirmOutcome:
        if self._carries_cards is not None:
            gateway = await self._gate.running_gateway(runtime_session_id)
            if not self._carries_cards(agent, gateway):
                logger.info(
                    "built-in %s of agent %s: conversation %s is on gateway %s, which carries no card; refused",
                    call.tool, agent, runtime_session_id, gateway or "-",
                )
                return ConfirmOutcome.NO_APPROVER
        outcome = await self._gate.confirm(
            agent, call.tool, dict(call.args), runtime_session_id=runtime_session_id, preview=builtin_preview(call),
            asks_inputs=False,
        )
        # The runtime makes the call with its own arguments: a card about it
        # asks yes or no, and nothing else can come back.
        return outcome if isinstance(outcome, ConfirmOutcome) else ConfirmOutcome.NO_APPROVER


def builtin_preview(call: BuiltinCall) -> CallPreview | None:
    """What the card shows of a built-in call: its changes as a diff (one file
    written whole, as its path and beginning), its command as a shell block,
    else its arguments under the runtime's title and the files it names — or
    None when the runtime said nothing beyond the arguments, which the card
    then shows as they are. The runtime's title heads the card when it gave
    one.

    A call that changes files lists every file it names, not only those its
    changes show: a file named with no change shown gets a row of its own and
    the card a danger marker — what the person reads is then not all the
    call does, and they are told so rather than refused the choice."""
    changed = tuple(dict.fromkeys(change.path for change in call.changes))
    named = tuple(dict.fromkeys(call.locations))
    if not call.changes and call.kind not in CHANGING_KINDS:
        files = tuple(PreviewRow(FILE_ROW, path) for path in named)
        if call.command:
            return CallPreview(
                call.title or "Run a command", files, danger=True,
                block_label="Command", block=call.command, block_language="shell",
            )
        if call.title or files:
            return _with_arguments(CallPreview(call.title or call.tool, files), call)
        return None
    unshown = tuple(path for path in named if path not in changed)
    rows = (
        *(PreviewRow(FILE_ROW, path) for path in changed),
        *(PreviewRow(UNSHOWN_FILE_ROW, path) for path in unshown),
        *((PreviewRow("Replaces", "every occurrence"),) if any(change.every_occurrence for change in call.changes) else ()),
    )
    if len(call.changes) == 1 and call.changes[0].old is None and not unshown:
        head, cut = _head(call.changes[0].new)
        return CallPreview(
            call.title or "Write a file", rows,
            block_label="Content, its beginning" if cut else "Content", block=head,
        )
    count = len(changed) + len(unshown)
    title = call.title or ("Change a file" if count == 1 else f"Change {count} files")
    if not call.changes:
        return _with_arguments(CallPreview(title, rows, danger=True), call)
    return CallPreview(
        title, rows, danger=bool(unshown),
        block_label="Changes", block="\n".join(_diff(change) for change in call.changes), block_language="diff",
    )


def _with_arguments(preview: CallPreview, call: BuiltinCall) -> CallPreview:
    """``preview`` with the call's arguments as its block, in JSON — as it is
    for a call with no arguments."""
    if not call.args:
        return preview
    return dataclasses.replace(
        preview, block_label="Arguments", block_language="json",
        block=json.dumps(dict(call.args), ensure_ascii=False, sort_keys=True, indent=2),
    )


def _diff(change: FileChange) -> str:
    """One change as a unified diff of the file's text, from nothing for a
    file written whole; a line saying so for one that leaves the text as it
    is (a move, as an adapter may show it)."""
    before = (change.old or "").splitlines(keepends=True)
    after = change.new.splitlines(keepends=True)
    lines = difflib.unified_diff(before, after, fromfile=f"a/{change.path}", tofile=f"b/{change.path}")
    text = "".join(line if line.endswith("\n") else line + "\n" for line in lines).rstrip("\n")
    return text or f"# {change.path}: its text unchanged"


def _head(text: str) -> tuple[str, bool]:
    """The beginning of ``text`` the card shows, and whether that is not all of it."""
    lines = text.splitlines()
    head = "\n".join(lines[:WRITTEN_HEAD_LINES])[:WRITTEN_HEAD_CHARS]
    return head, head != text.rstrip("\n")
