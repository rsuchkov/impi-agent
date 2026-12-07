"""The engine's answer when the adapter asks whether a tool may run.

ACP asks the client before a tool use (``session/request_permission``), with
the options the adapter offers: allow once or always, reject once or always.
The engine answers from the agent's allowlist and nothing else: a typed tool of
the engine's own server may run (the tool server behind it decides the rest,
as behind every door), a built-in the profile named may run, and anything
else is refused — a tool of another server, a built-in the profile left out, a
name the engine does not know. Always "once": the allowlist is the engine's to
remember, not the adapter's.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from crucible.runtimes.acp.adapters import Adapter

# The name the session knows the engine's server by: a tool is
# ``mcp__engine__<name>`` to the model, ``engine: <name>`` in a call's title —
# the SDK's name for an MCP tool, and the title form the ACP update carries.
ENGINE_SERVER_NAME = "engine"
_ENGINE_PREFIX = f"mcp__{ENGINE_SERVER_NAME}__"
_ENGINE_TITLE = f"{ENGINE_SERVER_NAME}: "

ALLOW_ONCE = "allow_once"
ALLOW_ALWAYS = "allow_always"
REJECT_ONCE = "reject_once"
REJECT_ALWAYS = "reject_always"


def tool_name(call: Mapping[str, Any], adapter: Adapter) -> str:
    """The tool a call (``tool_call`` update or a permission request's
    ``toolCall``, as a dict) is of, as the engine knows it: a typed tool by
    its bare name, a built-in by the runtime's own name. The protocol says it
    in ``name`` or the title; the adapter may say it in its own metadata
    (``Adapter.tool_named``). The call's input says nothing — it is the
    model's to write."""
    name = _named(call, adapter)
    if name.startswith(_ENGINE_PREFIX):
        return name[len(_ENGINE_PREFIX):]
    if name.startswith(_ENGINE_TITLE):
        return name[len(_ENGINE_TITLE):]
    return name


def is_engine_tool(call: Mapping[str, Any], adapter: Adapter) -> bool:
    """Whether the call is of the engine's own server."""
    name = _named(call, adapter)
    return name.startswith(_ENGINE_PREFIX) or name.startswith(_ENGINE_TITLE)


def _named(call: Mapping[str, Any], adapter: Adapter) -> str:
    return str(call.get("name") or adapter.tool_named(call) or call.get("title") or "")


def choose_permission(
    call: Mapping[str, Any], options: Sequence[Mapping[str, Any]], *, allowed: Collection[str], adapter: Adapter,
) -> str | None:
    """The id of the option to answer with — allow once for the engine's own
    tools and the built-ins in ``allowed`` (the runtime's names), reject once
    otherwise — or None when the adapter offered no option of that kind, which
    the caller answers as a denial."""
    permit = is_engine_tool(call, adapter) or tool_name(call, adapter) in allowed
    wanted = (ALLOW_ONCE, ALLOW_ALWAYS) if permit else (REJECT_ONCE, REJECT_ALWAYS)
    by_kind = {str(option.get("kind")): str(option.get("optionId")) for option in options if option.get("optionId")}
    for kind in wanted:
        if kind in by_kind:
            return by_kind[kind]
    return None
