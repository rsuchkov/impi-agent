# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pi's built-in tools as the port sees them: what kind of call each makes, the
files a call names, and what a finished call comes to as tool output.

pi names its built-ins by the port's own words (``read``, ``bash``, ``edit``…)
and reports no kind of its own, so the kinds are this table's; the files are
the ``path`` a call's arguments name. Its output, asked for, is read off the
call's arguments and its result: an edit is the changes it was asked to make
(``edits[]``, each ``oldText`` → ``newText``), a write the file written whole,
a command what it printed, anything else the text it returned.
"""

from collections.abc import Mapping
from typing import Any

from crucible.ports.agent.events import (
    OUTPUT_DIFF,
    OUTPUT_TERMINAL,
    OUTPUT_TEXT,
    TOOL_KIND_EDIT,
    TOOL_KIND_EXECUTE,
    TOOL_KIND_READ,
    TOOL_KIND_SEARCH,
    ToolOutput,
)

BUILTIN_KINDS: Mapping[str, str] = {
    "read": TOOL_KIND_READ,
    "ls": TOOL_KIND_READ,
    "grep": TOOL_KIND_SEARCH,
    "find": TOOL_KIND_SEARCH,
    "edit": TOOL_KIND_EDIT,
    "write": TOOL_KIND_EDIT,
    "bash": TOOL_KIND_EXECUTE,
}
EDIT_TOOL = "edit"
WRITE_TOOL = "write"


def is_builtin(name: str) -> bool:
    """Whether ``name`` is one of pi's built-in tools."""
    return name in BUILTIN_KINDS


def builtin_kind(name: str) -> str:
    """The kind of call a built-in makes; "" for any other tool."""
    return BUILTIN_KINDS.get(name, "")


def builtin_locations(name: str, args: Mapping[str, Any]) -> tuple[str, ...]:
    """The file a built-in call names (its ``path``); none for another tool,
    or a call that names none (a command, a search of the working folder)."""
    path = args.get("path")
    return (path,) if is_builtin(name) and isinstance(path, str) and path else ()


def builtin_outputs(
    call_id: str, name: str, args: Mapping[str, Any], result: Any, *, failed: bool,
) -> list[ToolOutput]:
    """What a finished built-in call comes to as output: the changes an edit
    made, the file a write wrote, what a command printed, the text anything
    else returned — or, for a call that failed, what it said. None for a tool
    that is not a built-in. An edit and a write are read off the arguments
    the way the tool bridge reads them for a person's card (``describeCall``
    in ``extension/confirm.ts``) — change one, change the other."""
    if not is_builtin(name):
        return []
    path = args.get("path") if isinstance(args.get("path"), str) else ""
    if not failed and name == EDIT_TOOL and path:
        edits = args.get("edits")
        pairs = [edit for edit in edits if isinstance(edit, Mapping)] if isinstance(edits, list) else [args]
        return [
            ToolOutput(call_id=call_id, tool=name, form=OUTPUT_DIFF, path=path, old=edit["oldText"], new=edit["newText"])
            for edit in pairs if isinstance(edit.get("oldText"), str) and isinstance(edit.get("newText"), str)
        ]
    if not failed and name == WRITE_TOOL and path and isinstance(args.get("content"), str):
        return [ToolOutput(call_id=call_id, tool=name, form=OUTPUT_DIFF, path=path, old=None, new=args["content"])]
    text = _result_text(result)
    if not text:
        return []
    form = OUTPUT_TERMINAL if builtin_kind(name) == TOOL_KIND_EXECUTE else OUTPUT_TEXT
    return [ToolOutput(call_id=call_id, tool=name, form=form, text=text)]


def _result_text(result: Any) -> str:
    """The text of a tool's result as pi reports it (``content``, text blocks)."""
    content = result.get("content") if isinstance(result, Mapping) else None
    if not isinstance(content, list):
        return ""
    return "".join(
        str(block.get("text") or "") for block in content if isinstance(block, Mapping) and block.get("type") == "text"
    )
