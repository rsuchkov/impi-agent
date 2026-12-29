# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a conversation has of the MCP servers that list their tools to a
person (``list_as: person``): the tools the server lists to the person whose
turn it is — an ``EntitlementSource`` of the engine's own.

Such a server may give different people different tools. Before a turn the
engine asks it, with the person's token, which of its tools they have
(``McpServers.listed_to``), and the conversation keeps those: the model is not
shown a tool the server would only refuse the person. Where there is nobody to
ask as — the conversation is several people's, the person has not connected
the account the server acts at, the server did not answer — the conversation
has none of the server's tools, and the model is told why in a line of the
turn's instructions, so that it can say what to do rather than say the
deployment cannot do it.

The source stands in front of the application's own (``inner``) and hands it
the ceiling already narrowed: where the person lacks any of a server's tools
the application sees the exact names they have (where they lack none, the
ceiling as it came), and narrows further by rules of its own.
"""

import asyncio
import logging
from collections.abc import Callable, Collection
from dataclasses import replace

from crucible.mcp.library import McpServer
from crucible.mcp.service import McpServers
from crucible.mcp.tools import CONNECT_HINT, mcp_tool_name, split_tool_name
from crucible.ports.agent.spec import AgentSpec
from crucible.ports.chat.types import IncomingMessage
from crucible.ports.connections import (
    ConnectionAccess,
    ConnectionsError,
    NotConnected,
    TokenGrant,
    acts_for_one_person,
)
from crucible.ports.entitlement import (
    Entitlement,
    EntitlementSource,
    shared_entitlement,
)
from crucible.tool_manifests import MCP_SERVER_TOOLS

logger = logging.getLogger(__name__)

# What the model is told of a server none of whose tools the conversation has
# — the engine's own words in the turn's instructions, one line a server.
NOT_ONE_PERSONS_LINE = (
    "The {server} tools are not offered in this conversation: they act as the person, which works only in a "
    "conversation that is theirs alone — a direct message with them. If they ask for what {server} does, tell "
    "them to ask there."
)
NOT_CONNECTED_LINE = (
    "The {server} tools are not offered: the user has not connected their {provider} account, which {server} "
    "acts as them at. {connect_hint}."
)
TOKEN_REFUSED_LINE = (
    "The {server} tools are not offered: {server} no longer accepts the user's connection, so it has ended. "
    "If they ask for what {server} does, ask them to connect their {provider} account again in a direct "
    "message with you."
)
NOT_ANSWERED_LINE = (
    "The {server} tools are not offered right now: {server} did not say which of them the user has. If they "
    "ask for what {server} does, say it is unavailable at the moment and to ask again in a minute."
)
NOT_REVIEWED_LINE = (
    "The {server} tools are not offered yet: the ones {server} gives the user are waiting for this deployment's "
    "operator to review them. If they ask for what {server} does, say so, and that it is not something they "
    "can fix themselves."
)
NONE_THEIRS_LINE = (
    "The {server} tools are not offered: {server} gives the user none of them. If they ask for what {server} "
    "does, say their account there has no access to it."
)

# A person's connections for the message they sent, as far as the agent may
# use them; None where the turn acts for nobody the application can name.
ConnectionsOf = Callable[[str, IncomingMessage], ConnectionAccess | None]


class PersonListingEntitlements:
    """An ``EntitlementSource`` that leaves a conversation, of each server
    that lists its tools to a person, the tools it lists to the person whose
    message opens the turn. ``connections_of`` is the application's rule for
    whose accounts that is; ``one_persons`` its conversation keying's word on
    whether a conversation is one person's own (``ConversationKey``) — without
    it only a direct message is. Every other tool, and a turn of an agent that
    names no such server's tool, is left as it came."""

    def __init__(
        self,
        servers: McpServers,
        spec_of: Callable[[str], AgentSpec | None],
        connections_of: ConnectionsOf,
        *,
        one_persons: Callable[[str, IncomingMessage], bool] | None = None,
        connect_hint: str = CONNECT_HINT,
        inner: EntitlementSource | None = None,
    ) -> None:
        self._servers = servers
        self._spec_of = spec_of
        self._connections_of = connections_of
        self._one_persons = one_persons
        self._connect_hint = connect_hint.rstrip(".")
        self._inner = inner

    async def entitlement(
        self, agent: str, msg: IncomingMessage, *, tools: Collection[str] | None = None
    ) -> Entitlement:
        spec = self._spec_of(agent)
        ceiling = tools if tools is not None else (spec.tools if spec is not None else None)
        mine, lines = Entitlement(tools=tools), ()
        if ceiling is not None:
            kept, lines = await self._without_unlisted(agent, msg, tuple(ceiling))
            if kept is not None:
                mine = Entitlement(tools=kept)
        if self._inner is None:
            return replace(mine, instructions="\n\n".join(lines))
        # The application is told what the person has, so that what it says of
        # tools and takes from them is said and taken of those.
        theirs = await self._inner.entitlement(agent, msg, tools=mine.tools)
        joined = shared_entitlement([mine, theirs])
        return replace(
            theirs, tools=joined.tools, agents=joined.agents,
            instructions="\n\n".join(text for text in (theirs.instructions, *lines) if text),
        )

    async def _without_unlisted(
        self, agent: str, msg: IncomingMessage, ceiling: tuple[str, ...]
    ) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
        """``ceiling`` without the tools of person-listing servers that the
        person does not have — None when it loses nothing — and what the model
        is told of each server it lost every tool of. An entry that stands for
        a server's tools whole (``mcp__<server>__*``) is read as the tools the
        server has pinned; an entry of anything else is left as it is."""
        person_servers = {server.name: server for server in self._servers.servers if server.listed_by_person}
        pinned: dict[str, list[str]] = {}
        for tool in self._servers.tools():
            if tool.server.name in person_servers:
                pinned.setdefault(tool.server.name, []).append(tool.name)
        names: list[str] = []  # the ceiling, a person-listing server's tools spelled out
        by_server: dict[str, list[str]] = {}
        for entry in ceiling:
            split = split_tool_name(entry)
            server = split[0] if split is not None else ""
            spelled = pinned.get(server, []) if MCP_SERVER_TOOLS.match(entry) else [entry]
            if server not in person_servers:
                spelled = [entry]
            for name in spelled:
                if name in names:
                    continue
                names.append(name)
                if server in person_servers and name in pinned.get(server, ()):
                    by_server.setdefault(server, []).append(name)
        if not by_server:
            return None, ()
        answers = await asyncio.gather(*(self._listed(agent, msg, person_servers[server]) for server in by_server))
        lost: set[str] = set()
        lines: list[str] = []
        for (server, own), (listed, line) in zip(by_server.items(), answers, strict=True):
            lost |= {name for name in own if name.removeprefix(mcp_tool_name(server, "")) not in listed}
            if line:
                lines.append(line)
        if not lost:
            return None, tuple(lines)
        return tuple(name for name in names if name not in lost), tuple(lines)

    async def _listed(self, agent: str, msg: IncomingMessage, server: McpServer) -> tuple[frozenset[str], str]:
        """The server's tools the person has, by its own names, and — when
        they have none — the line that says why."""
        try:
            return await self._ask(agent, msg, server)
        except Exception:  # noqa: BLE001 - the turn runs without the server's tools rather than not at all
            logger.warning("mcp %s: could not tell which of its tools a person has", server.name, exc_info=True)
            return frozenset(), NOT_ANSWERED_LINE.format(server=server.name)

    async def _ask(self, agent: str, msg: IncomingMessage, server: McpServer) -> tuple[frozenset[str], str]:
        one_persons = acts_for_one_person(msg.turn, direct=msg.direct) or (
            self._one_persons is not None and self._one_persons(agent, msg)
        )
        if not one_persons:
            return frozenset(), NOT_ONE_PERSONS_LINE.format(server=server.name)
        access = self._connections_of(agent, msg)
        providers = server.connection_providers()
        if access is None or any(provider not in access.providers for provider in providers):
            # A turn that acts for nobody (a caller's asserted id, a scheduled
            # run), or an account nobody can connect here: nothing to say to a
            # person about, and nothing to list as.
            return frozenset(), ""
        grants: list[TokenGrant] = []
        for provider in providers:
            try:
                grants.append(await access.grant(provider))
            except NotConnected:
                return frozenset(), NOT_CONNECTED_LINE.format(
                    server=server.name, provider=provider, connect_hint=self._connect_hint,
                )
            except ConnectionsError:
                return frozenset(), NOT_ANSWERED_LINE.format(server=server.name)
        listing = await self._servers.listed_to(server.name, grants)
        if listing.refused:
            # As a call's 401 is read: the connection the token came from is over.
            for grant in grants:
                await access.forget(grant)
            return frozenset(), TOKEN_REFUSED_LINE.format(
                server=server.name, provider=", ".join(grant.provider for grant in grants),
            )
        if listing.tools is None:
            return frozenset(), NOT_ANSWERED_LINE.format(server=server.name)
        if not listing.tools:
            line = NOT_REVIEWED_LINE if listing.unreviewed else NONE_THEIRS_LINE
            return frozenset(), line.format(server=server.name)
        return listing.tools, ""
