# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What of a profile's tool list a conversation keeps when its entitlement
names fewer tools.

A profile may name an MCP server's tools by pattern (``mcp__<server>__*``) and
an entitlement name some of them one by one: those are kept, as the plain
names it names are, in the profile's order.
"""

from crucible.tool_manifests import MCP_SERVER_TOOLS


def kept_tools(listed: tuple[str, ...], allowed: tuple[str, ...]) -> tuple[str, ...]:
    """What of a profile's ``listed`` tools a conversation ``allowed`` keeps,
    in the profile's order: a name it was given, and for an entry
    ``mcp__<server>__*`` the server's tools it was given by name — or the
    entry itself, when it was given whole. A server none of whose tools was
    given goes."""
    given = set(allowed)
    kept: list[str] = []
    for entry in listed:
        if entry in given:
            kept.append(entry)
        elif MCP_SERVER_TOOLS.match(entry):
            prefix = entry[: -len("*")]
            kept += [name for name in allowed if name.startswith(prefix)]
    return tuple(dict.fromkeys(kept))
