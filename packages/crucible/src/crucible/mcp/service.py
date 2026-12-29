# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""McpServers: the declared servers, connected, checked against their snapshots
and called.

Built before the tool registry, synchronously, from the snapshots alone: that
is what a tool is at startup, whatever the server says now. ``start`` then
connects every server and compares; ``recheck`` compares again — on a timer,
when a server says its tools changed, and when the operator reloads after a
review. An untrusted server whose tools differ from the snapshot has them
withdrawn — the model will not read a description nobody reviewed — and the
operator is told to review and refresh; a trusted server's snapshot is
rewritten and the tools follow it. A server that cannot be reached keeps its
tools advertised and answers each call with the error, the way any service
down does.

A server that lists its tools only to a person (``list_as: person``) is not
asked by a check: its tools stand on the snapshot, and which of them a person
has is asked of the server with that person's token before a turn of theirs
(``listed_to``, kept a while by ``PersonListings``). A person is shown a tool
the server listed them when the snapshot holds it exactly as listed. A tool
the snapshot lacks, or holds with another definition, is shown to nobody on
that listing's word: on an untrusted server the log says so, for the operator
to pin it as a person who is listed it, and the server's other tools go on; a
trusted server's snapshot takes it beside the
ones it had — it never shrinks from a person's listing — which ``run``
applies under the lock a check holds, so a reload in between is never undone
by a listing taken before it.

A tool pinned while the engine runs — a trusted server's new one, a snapshot
a review refreshed — joins the tools at once (``CheckReport.added``); the
registry is no longer what it was at startup.
"""

import asyncio
import logging
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, cast

from crucible.mcp.library import (
    CONNECTION_REF,
    McpConfigError,
    McpLibrary,
    McpServer,
    with_values,
)
from crucible.mcp.person_listings import (
    LISTING_TIMEOUT_S,
    PersonListing,
    PersonListings,
    ServerListing,
    listed_person,
)
from crucible.mcp.protocol import (
    UNREACHABLE,
    CallResult,
    HttpTransport,
    McpClient,
    McpError,
    StdioTransport,
    ToolDefinition,
    Transport,
)
from crucible.mcp.snapshot import Snapshot, digest
from crucible.mcp.tools import CONNECT_HINT, McpTool, connection_headers
from crucible.ports.connections import TokenGrant
from crucible.ports.telemetry import McpChecked, Telemetry
from crucible.tools.base import Tool

logger = logging.getLogger(__name__)

# How many unreviewed definitions of one server a process says in its log,
# and remembers having said: past it a server that lists something else every
# time is no longer told of.
UNREVIEWED_SAID_MAX = 2000
# How many listings with something to pin wait for ``run`` at one server: an
# application that never runs it must not gather them without end.
_LISTINGS_TO_PIN_MAX = 20
# The names a tool of a person's listing may have — what the protocol asks of
# a name, and never '-' or '.' first. A listing reaches the log and an
# operator's terminal before anybody has read it, so a name of anything else
# is not taken at all.
PLAIN_TOOL_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")

# A server saying its tools changed, unasked (a legacy server on stdio does).
TOOLS_CHANGED = "notifications/tools/list_changed"

TransportFactory = Callable[[McpServer], Transport]


def default_transport(server: McpServer) -> Transport:
    if server.is_http:
        return HttpTransport(server.url, server.headers, timeout_s=server.timeout_s)
    return StdioTransport(server.command, server.args, server.env, server.cwd, timeout_s=server.timeout_s)


@dataclass
class CheckReport:
    """What a check of the servers found — at start or on a recheck — for the
    log and for the tool wiring: which tools to withdraw, which a review
    handed back, whose definitions moved, which tools are new."""

    connected: list[str] = field(default_factory=list)
    unreachable: dict[str, str] = field(default_factory=dict)  # server -> why
    refreshed: list[str] = field(default_factory=list)  # servers whose definitions moved (a trusted pin, an adopted snapshot)
    withdrawn: dict[str, tuple[str, ...]] = field(default_factory=dict)  # untrusted server -> tool names
    restored: dict[str, tuple[str, ...]] = field(default_factory=dict)  # server -> tool names handed back
    unpinned: list[str] = field(default_factory=list)  # servers whose tools nobody pinned yet
    skipped: list[str] = field(default_factory=list)  # servers not asked: fresh by their own ttl
    left_to_person: list[str] = field(default_factory=list)  # servers not asked: listed to a person alone
    added: dict[str, tuple[McpTool, ...]] = field(default_factory=dict)  # server -> tools pinned since the registry was built

    @property
    def withdrawn_tools(self) -> tuple[str, ...]:
        return tuple(name for names in self.withdrawn.values() for name in names)

    @property
    def restored_tools(self) -> tuple[str, ...]:
        return tuple(name for names in self.restored.values() for name in names)

    @property
    def added_tools(self) -> tuple[Tool, ...]:
        """The new tools, as the registry's port sees them (``McpServers.registry_tools``)."""
        return tuple(cast(Tool, tool) for tools in self.added.values() for tool in tools)


class McpServers:
    def __init__(
        self,
        library: McpLibrary,
        values: Mapping[str, str],
        *,
        transport_factory: TransportFactory = default_transport,
        telemetry: Telemetry | None = None,
        connect_hint: str = CONNECT_HINT,
        person_listing_timeout_s: float = LISTING_TIMEOUT_S,
        unreviewed_said_max: int = UNREVIEWED_SAID_MAX,
    ) -> None:
        self._library = library
        # Per untrusted server, the unreviewed (tool, digest) this process
        # said in the log, and the servers said once to have used their share.
        self._unreviewed_said: dict[str, set[tuple[str, str]]] = {}
        self._unreviewed_said_max = unreviewed_said_max
        self._said_full: set[str] = set()
        self._odd_names: set[tuple[str, str]] = set()  # (server, tool) said once to have a name not taken
        # Per trusted server, the wordings (tool, digest) this process pinned
        # from a person's listing or replaced by one: each is pinned once, so
        # a server that words a tool differently for different people does not
        # have the snapshot rewritten at every listing.
        self._wordings_pinned: dict[str, set[tuple[str, str]]] = {}
        self._telemetry = telemetry  # where a call's and a check's events go (None = nobody listens)
        self._connect_hint = connect_hint  # what a tool tells the model when the person's account is missing
        self._values = values  # what ${NAME} in a server entry is filled from
        self._transport_factory = transport_factory
        self._servers: dict[str, McpServer] = {}
        self._clients: dict[str, McpClient] = {}
        self._tools: dict[str, list[McpTool]] = {}
        self._digests: dict[str, str] = {}  # the snapshot each server's tools stand on
        self._pinned_tools: dict[str, tuple[ToolDefinition, ...]] = {}  # that snapshot's definitions
        self._withdrawn: set[str] = set()  # untrusted servers whose tools are withdrawn
        self._withdrawn_at: dict[str, datetime] = {}  # when each was withdrawn (UTC)
        self._unreachable: set[str] = set()  # servers the last check could not reach
        self._unpinned: set[str] = set()  # untrusted servers said to have no snapshot
        self._listed_at: dict[str, float] = {}  # when each server last listed its tools (monotonic)
        self._ttl_s: dict[str, float] = {}  # how long that listing is fresh, by the server's word
        self._changed: set[str] = set()  # servers that said their tools changed, not yet rechecked
        # What trusted servers listed to people that their snapshots lack, as
        # it came (definitions, server info), not yet pinned: ``run`` does that.
        self._listings_to_pin: dict[str, list[tuple[tuple[ToolDefinition, ...], Mapping[str, Any]]]] = {}
        # Each person's listing of a server that lists to a person alone.
        # ``listing_timeout_s`` is how long a turn waits for one.
        self._listings = PersonListings(self._list_as_person, self._shown_to_person, timeout_s=person_listing_timeout_s)
        # Held by a check for its whole body and by ``run`` while it compares
        # and applies a person's listing: one finding at a time.
        self._check_lock = asyncio.Lock()
        self._nudge = asyncio.Event()
        self._checked = False
        for server in library.list():
            self._servers[server.name] = server
            snapshot = library.snapshot(server.name)
            self._tools[server.name] = (
                [self._tool(server, definition) for definition in snapshot.tools if server.allows(definition.name)]
                if snapshot is not None
                else []
            )
            if snapshot is not None:
                self._digests[server.name] = snapshot.digest
                self._pinned_tools[server.name] = snapshot.tools

    @property
    def servers(self) -> tuple[McpServer, ...]:
        return tuple(self._servers.values())

    def tools(self) -> tuple[McpTool, ...]:
        """Every pinned tool of every server, for the registry."""
        return tuple(tool for tools in self._tools.values() for tool in tools)

    def registry_tools(self) -> tuple[Tool, ...]:
        """The same, as the registry's port sees them. ``McpTool`` carries a
        definition per instance where the port declares class attributes; the
        registry reads them from the instance either way, and this is the one
        seam where that is said."""
        return tuple(cast(Tool, tool) for tool in self.tools())

    def _tool(self, server: McpServer, definition: ToolDefinition) -> McpTool:
        return McpTool(
            server, definition, self._caller(server.name), telemetry=self._telemetry, connect_hint=self._connect_hint,
            forget_listing=lambda grants: self.forget_listing(server.name, grants),
        )

    def _caller(self, server: str):
        async def call(tool: str, arguments: Mapping[str, Any], headers: Mapping[str, str]) -> CallResult:
            return await self.call(server, tool, arguments, headers)

        return call

    async def client(self, name: str) -> McpClient:
        """The server's standing connection: its own headers, never a person's
        — a call with a person's token rides a connection of its own."""
        client = self._clients.get(name)
        if client is None:
            server = without_connection_headers(with_values(self._servers[name], self._values))
            client = self._clients[name] = McpClient(self._transport_factory(server))
            client.on_notification = lambda method, name=name: self._notified(name, method)
        return client

    def _notified(self, name: str, method: str) -> None:
        if method == TOOLS_CHANGED:
            self._changed.add(name)
            self._nudge.set()

    async def call(
        self, server: str, tool: str, arguments: Mapping[str, Any], headers: Mapping[str, str]
    ) -> CallResult:
        """Call once; a connection that failed before the request left is
        dropped and the call tried once more on a fresh one — a server
        restarted between calls is the ordinary case, not an error worth the
        model's attention. A request that did leave is not tried again: the
        server may have run it, and a second run under one card is a second
        action nobody confirmed."""
        if headers:
            # A per-call credential: this call's connection carries it, alone.
            spec = with_values(self._servers[server], self._values)
            client = McpClient(self._transport_factory(_with_headers(spec, headers)))
            try:
                return await client.call_tool(tool, arguments)
            finally:
                await client.close()
        client = await self.client(server)
        try:
            return await client.call_tool(tool, arguments)
        except McpError as exc:
            if exc.code != UNREACHABLE or exc.sent:
                raise
            logger.warning("mcp %s: %s; reconnecting", server, exc)
            await self._drop(server)
        return await (await self.client(server)).call_tool(tool, arguments)

    async def _drop(self, server: str) -> None:
        client = self._clients.pop(server, None)
        if client is not None:
            try:
                await client.close()
            except Exception:
                logger.debug("mcp %s: close failed", server, exc_info=True)

    async def listed_to(self, server: str, grants: Sequence[TokenGrant]) -> PersonListing:
        """Which of the server's tools the person the grants are has: the
        server's own names for the ones it lists to them that stand on the
        snapshot as listed. Asked of the server with their token, and kept a
        while (``PersonListings``): a turn asks before it starts, so this
        waits no longer than the listing's own timeout, and a server that
        does not answer leaves them the last listing it gave them."""
        spec = self._servers[server]
        headers = connection_headers(spec, {grant.provider: grant for grant in grants})
        return await self._listings.listed_to(listed_person(server, grants), headers)

    def forget_listing(self, server: str, grants: Sequence[TokenGrant]) -> None:
        """What the server lists the person changed — a call of theirs said
        so: their next turn asks it again."""
        self._listings.forget(listed_person(server, grants))

    async def _list_as_person(self, server: str, headers: Mapping[str, str]) -> ServerListing:
        """The server's tools as it lists them over a connection carrying a
        person's headers, opened for the listing and closed after it."""
        spec = with_values(self._servers[server], self._values)
        client = McpClient(self._transport_factory(_with_headers(spec, headers)))
        try:
            definitions = await client.list_tools()
            return definitions, dict(client.server_info), client.list_ttl_s
        finally:
            await client.close()

    async def _shown_to_person(
        self, name: str, definitions: tuple[ToolDefinition, ...], server_info: Mapping[str, Any],
    ) -> PersonListing:
        """Of what the server listed a person, the tools they are shown, by
        the server's trust. Untrusted: the ones the snapshot holds exactly as
        listed — the rest, new or pinned with another definition, nobody
        reviewed, and the log says so. Trusted: the ones the snapshot
        holds by name, however this listing words them (the server's word is
        taken, and it may word a tool differently for different people) — a
        new tool or another wording is left for ``run`` to pin."""
        server = self._servers[name]
        pinned = {d.name: d.to_wire() for d in self._pinned_tools.get(name, ())}
        offered = tuple(d for d in definitions if server.allows(d.name) and self._plainly_named(name, d.name))
        unreviewed = tuple(d for d in offered if pinned.get(d.name) != d.to_wire())
        if server.trusted:
            new = any(d.name not in pinned for d in unreviewed)
            if new or any(self._wording_to_pin(name, d) for d in unreviewed):
                waiting = self._listings_to_pin.setdefault(name, [])
                waiting.append((offered, dict(server_info)))
                del waiting[:-_LISTINGS_TO_PIN_MAX]
                self._nudge.set()
            theirs = frozenset(d.name for d in offered if d.name in pinned)
            # Only tools about to be pinned: not theirs yet, and not for long —
            # no answer, rather than "none" or a review nobody is asked for.
            return PersonListing(theirs if theirs or not new else None)
        if unreviewed:
            self._say_unreviewed(name, unreviewed, pinned)
        return PersonListing(
            frozenset(d.name for d in offered if pinned.get(d.name) == d.to_wire()), unreviewed=bool(unreviewed),
        )

    def _wording_to_pin(self, name: str, definition: ToolDefinition) -> bool:
        """Whether another wording of a tool a trusted server has pinned is
        one to pin: not one this process pinned or replaced before."""
        met = self._wordings_pinned.get(name, ())
        return len(met) < self._unreviewed_said_max and (definition.name, digest((definition,))) not in met

    def _plainly_named(self, server: str, tool: str) -> bool:
        """Whether a listed tool has a name the engine takes; said once of one that has not."""
        if PLAIN_TOOL_NAME.fullmatch(tool):
            return True
        said = (server, tool[:129])
        if said not in self._odd_names and len(self._odd_names) < self._unreviewed_said_max:
            self._odd_names.add(said)
            logger.warning(
                "mcp %s: lists a tool whose name is not letters, digits, '_', '.' and '-', a letter, digit or '_' "
                "first (%r); it is not taken", server, tool[:64],
            )
        return False

    def _say_unreviewed(self, name: str, definitions: tuple[ToolDefinition, ...], pinned: Mapping[str, Any]) -> None:
        """Say in the log what an untrusted server listed a person and nobody
        reviewed, once per definition between two reviews of the server."""
        said = self._unreviewed_said.setdefault(name, set())
        for definition in definitions:
            mark = (definition.name, digest((definition,)))
            if mark in said:
                continue
            if len(said) >= self._unreviewed_said_max:
                # A server that lists something else every time would fill the
                # log and this set: enough of it is told of, and that said once.
                if name not in self._said_full:
                    self._said_full.add(name)
                    logger.error(
                        "mcp %s: more than %d unreviewed definitions were listed to people since its last review; "
                        "no more are told of until its next review", name, self._unreviewed_said_max,
                    )
                return
            said.add(mark)
            logger.warning(
                "mcp %s: lists a person %s, %s; it is shown to nobody until it is pinned as a person it is listed to",
                name, definition.name,
                "which is pinned with another definition" if definition.name in pinned else "which is not pinned",
            )

    def _compare_person_listings(self) -> CheckReport | None:
        """Pin what trusted servers listed to people since the last time and
        their snapshots lacked, and say what changed; None when there was
        nothing. Called under ``_check_lock``."""
        listings, self._listings_to_pin = self._listings_to_pin, {}
        if not listings:
            return None
        report = CheckReport()
        for name, taken in listings.items():
            report.connected.append(name)
            for definitions, server_info in taken:
                self._compare_person_listing(name, definitions, server_info, report)
        self._tell_checked(report)
        return report

    def _compare_person_listing(
        self, name: str, definitions: tuple[ToolDefinition, ...], server_info: Mapping[str, Any], report: CheckReport,
    ) -> None:
        """A person's listing of a trusted server against its snapshot, tool
        by tool. A tool the listing lacks is no change — the person may see
        fewer — while a new tool or another wording is: the snapshot takes it
        beside the ones it had. The snapshot added to is the one on disk,
        read again: another replica's listing may have added to it since this
        process read it, and what it added stays. With a new tool every
        person's listing of the server is taken anew — it is now one they may
        be shown."""
        if name not in self._pinned_tools or not self._servers[name].trusted:
            return  # nothing pinned to add to (the next review says so); or a review made it untrusted meanwhile
        try:
            on_disk = self._library.snapshot(name)
        except McpConfigError as exc:
            logger.error("mcp %s: %s", name, exc)
            return
        if on_disk is not None and on_disk.digest != self._digests.get(name):
            # Another replica's listing pinned something since: this one's too.
            self._stand_on(name, on_disk, report)
        pinned = self._pinned_tools[name]
        held = {d.name: d for d in pinned}
        met = self._wordings_pinned.setdefault(name, set())
        moved: list[ToolDefinition] = []
        for definition in definitions:
            was = held.get(definition.name)
            if was is None:
                moved.append(definition)
            elif was.to_wire() != definition.to_wire() and self._wording_to_pin(name, definition):
                # Pinned once, and the one it replaces never again: the latest
                # wording the server came up with stands.
                met.update({(definition.name, digest((definition,))), (was.name, digest((was,)))})
                moved.append(definition)
        if not moved:
            return
        names = {d.name for d in moved}
        self._pin(name, (*(d for d in pinned if d.name not in names), *moved), server_info, report)
        if name not in report.refreshed:
            report.refreshed.append(name)
        if any(d.name not in held for d in moved):
            self._listings.forget_server(name)
        logger.info("mcp %s: a person's listing has %d new or changed tool(s); pinned (trusted)", name, len(moved))

    def _withdraw(self, name: str, report: CheckReport) -> None:
        self._withdrawn.add(name)
        self._withdrawn_at[name] = datetime.now(timezone.utc)
        report.withdrawn[name] = self._tool_names(name)

    async def start(self) -> CheckReport:
        """Connect every server, all at once, and check each one's tools
        against its snapshot — the first review."""
        return await self.recheck(reviewed=True)

    async def recheck(self, names: Collection[str] | None = None, *, reviewed: bool = False) -> CheckReport:
        """Ask the servers for their tools again and compare with the snapshot.
        Every server when ``names`` is None, else those; a server still fresh
        by the ttl its last listing carried is skipped unless named or
        ``reviewed``. ``reviewed`` says a person looked (the operator's reload
        after pinning anew): the snapshots are read from disk again, one that
        changed is adopted, and a withdrawn server whose tools match it is
        handed back. Without a review a withdrawn server stays withdrawn, its
        tools back to the snapshot or not. Holds ``_check_lock`` throughout."""
        async with self._check_lock:
            return await self._recheck(names, reviewed=reviewed)

    async def _recheck(self, names: Collection[str] | None, *, reviewed: bool) -> CheckReport:
        report = CheckReport()
        due: list[str] = []
        for name in self._servers:
            if names is not None and name not in names:
                continue
            if names is None and not reviewed and self._fresh(name):
                report.skipped.append(name)
                continue
            if reviewed and not self._adopt(name, report):
                continue
            if self._servers[name].listed_by_person:
                self._leave_to_person(name, report, reviewed=reviewed)
                continue
            due.append(name)
        listed = await asyncio.gather(*(self._list(name) for name in due), return_exceptions=True)
        for name, outcome in zip(due, listed, strict=True):
            if isinstance(outcome, BaseException):
                report.unreachable[name] = str(outcome)
                if name not in self._unreachable:
                    logger.warning(
                        "mcp %s: not reached%s: %s", name, "" if self._checked else " at startup", outcome
                    )
                self._unreachable.add(name)
                await self._drop(name)
                continue
            client, definitions = outcome
            self._listed_at[name] = time.monotonic()
            self._ttl_s[name] = client.list_ttl_s or 0.0
            if name in self._unreachable:
                self._unreachable.discard(name)
                logger.info("mcp %s: reached again", name)
            report.connected.append(name)
            self._compare_with_snapshot(name, definitions, client.server_info, report, reviewed=reviewed)
        self._checked = True
        self._tell_checked(report)
        return report

    def _compare_with_snapshot(
        self, name: str, definitions: tuple[ToolDefinition, ...], server_info: Mapping[str, Any],
        report: CheckReport, *, reviewed: bool = False,
    ) -> None:
        """The server's tools as it listed them, against the snapshot they
        stand on: a trusted server's are pinned, an untrusted server's that
        differ are withdrawn, and — after a review — a withdrawn server's that
        match again are handed back. What happened goes in ``report``."""
        server = self._servers[name]
        if name not in self._digests:
            if server.trusted:
                self._pin(name, definitions, server_info, report)
                report.refreshed.append(name)
            else:
                report.unpinned.append(name)
                if name not in self._unpinned:
                    self._unpinned.add(name)
                    logger.error(
                        "mcp %s: no snapshot of its tools — nothing is advertised until "
                        "they are reviewed and pinned", name,
                    )
            return
        if digest(definitions) == self._digests[name]:
            if reviewed and name in self._withdrawn:
                self._hand_back(name, report)
                logger.info("mcp %s: its tools match the reviewed snapshot again; handed back", name)
            return
        if server.trusted:
            self._pin(name, definitions, server_info, report)
            report.refreshed.append(name)
            logger.info("mcp %s: tools changed; the snapshot follows (trusted)", name)
        elif name not in self._withdrawn:
            self._withdraw(name, report)
            logger.error(
                "mcp %s: its tools differ from the reviewed snapshot; %d tool(s) withdrawn "
                "until they are reviewed and pinned again", name, len(report.withdrawn[name]),
            )

    def _hand_back(self, name: str, report: CheckReport) -> None:
        self._withdrawn.discard(name)
        self._withdrawn_at.pop(name, None)
        report.restored[name] = self._tool_names(name)

    def _leave_to_person(self, name: str, report: CheckReport, *, reviewed: bool) -> None:
        """A check meets a server that lists its tools to a person alone: not asked.
        With no snapshot nothing is advertised — nothing could list it — and
        the log says how to take one; with one, its tools stand on it. A
        review that finds a snapshot taken after a withdrawn server was
        withdrawn hands it back, the same tools or not: pinning it was the
        review, and the listing a check cannot take."""
        if name not in self._digests:
            report.unpinned.append(name)
            if name not in self._unpinned:
                self._unpinned.add(name)
                logger.error(
                    "mcp %s: no snapshot of its tools, and it lists them only to a person "
                    "(list_as: person) — nothing is advertised until they are pinned: take its snapshot "
                    "with a person's connection", name,
                )
            return
        report.left_to_person.append(name)
        if not self._checked:
            logger.info(
                "mcp %s: lists its tools to a person (list_as: person); each is shown the pinned tools it lists them", name
            )
        if reviewed and name in self._withdrawn and self._pinned_since_withdrawn(name):
            self._hand_back(name, report)
            logger.info("mcp %s: a snapshot was pinned after its tools were withdrawn; handed back", name)

    def _pinned_since_withdrawn(self, name: str) -> bool:
        """Whether the snapshot on disk was taken after the server's tools
        were withdrawn — by its ``taken_at``, which the one who pinned it
        wrote; to the second, so a snapshot taken in the second of the
        withdrawal does not count."""
        withdrawn_at = self._withdrawn_at.get(name)
        try:
            snapshot = self._library.snapshot(name)
        except McpConfigError:
            return False
        if withdrawn_at is None or snapshot is None:
            return False
        try:
            taken_at = datetime.fromisoformat(snapshot.taken_at)
        except ValueError:
            return False
        if taken_at.tzinfo is None:
            taken_at = taken_at.replace(tzinfo=timezone.utc)
        return taken_at > withdrawn_at

    def _tell_checked(self, report: CheckReport) -> None:
        if self._telemetry is None:
            return
        # One word per server, the most specific winning: a server that was
        # reached and refreshed is told ``refreshed``, not ``connected``.
        # Precedence, rising: connected < unreachable < unpinned < refreshed <
        # withdrawn < restored.
        results: dict[str, str] = {name: "connected" for name in report.connected}
        results.update({name: "unreachable" for name in report.unreachable})
        results.update({name: "unpinned" for name in report.unpinned})
        results.update({name: "refreshed" for name in report.refreshed})
        results.update({name: "withdrawn" for name in report.withdrawn})
        results.update({name: "restored" for name in report.restored})
        for name, result in results.items():
            try:
                self._telemetry.record(McpChecked(server=name, result=result))
            except Exception:  # noqa: BLE001 - telemetry must never cost the check
                logger.warning("telemetry failed to record an MCP check", exc_info=True)

    async def run(self, interval_s: float, apply: Callable[[CheckReport], None]) -> None:
        """Recheck on a timer (``interval_s``; 0 for no timer) and at once when
        a server says its tools changed; ``apply`` gets what each check found.
        A trusted server's listing to a person that its snapshot lacks
        something of wakes it too: pinned and applied then. Runs until
        cancelled."""
        # The timer keeps its own deadline: a wake for a listing or a change
        # notice must not put the round off, or steady use would starve it.
        due_at = time.monotonic() + interval_s if interval_s else None
        while True:
            timed_out = False
            wait_s = None if due_at is None else max(0.0, due_at - time.monotonic())
            try:
                await asyncio.wait_for(self._nudge.wait(), timeout=wait_s)
            except TimeoutError:
                timed_out = True
            if due_at is not None and time.monotonic() >= due_at:
                timed_out = True
                due_at = time.monotonic() + interval_s
            self._nudge.clear()
            async with self._check_lock:
                # Compared and applied with no await between, under the lock
                # a reload's check holds: neither undoes the other.
                found = self._compare_person_listings()
                if found is not None:
                    apply(found)
            changed, self._changed = self._changed, set()
            if changed or timed_out:
                apply(await self.recheck(names=changed or None))

    def _fresh(self, name: str) -> bool:
        """Whether the server's last listing is still good by its own ttl."""
        listed_at = self._listed_at.get(name)
        return listed_at is not None and time.monotonic() - listed_at < self._ttl_s.get(name, 0.0)

    def _tool_names(self, server: str) -> tuple[str, ...]:
        """The server's tools as the registry names them."""
        return tuple(tool.name for tool in self._tools.get(server, ()))

    def _adopt(self, name: str, report: CheckReport) -> bool:
        """Read the server's snapshot from disk again: a different one than the
        tools stand on is what a review wrote, and the tools follow it; one that
        is gone takes an untrusted server's tools with it. False when the file
        cannot be read (said in the log; the server is left as it was)."""
        try:
            snapshot = self._library.snapshot(name)
        except McpConfigError as exc:
            logger.error("mcp %s: %s", name, exc)
            return False
        if snapshot is None:
            self._pinned_tools.pop(name, None)
            if self._digests.pop(name, None) is not None and not self._servers[name].trusted and name not in self._withdrawn:
                self._withdraw(name, report)
                logger.error(
                    "mcp %s: its snapshot is gone; %d tool(s) withdrawn until they are pinned again",
                    name, len(report.withdrawn[name]),
                )
        elif snapshot.digest != self._digests.get(name):
            self._stand_on(name, snapshot, report)
        # A review: what is still not pinned as listed after it is said
        # again at its next listing.
        self._unreviewed_said.pop(name, None)
        self._said_full.discard(name)
        return True

    def _stand_on(self, name: str, snapshot: Snapshot, report: CheckReport) -> None:
        """The tools stand on this snapshot from here: another than the one
        they stood on, read from disk. What each person is shown is read off
        it, so every listing of the server is taken anew."""
        self._digests[name] = snapshot.digest
        self._pinned_tools[name] = snapshot.tools
        self._unpinned.discard(name)
        self._follow(name, snapshot.tools, report)
        if name not in report.refreshed:
            report.refreshed.append(name)
        self._listings.forget_server(name)

    async def _list(self, name: str) -> tuple[McpClient, tuple[ToolDefinition, ...]]:
        client = await self.client(name)
        return client, await client.list_tools()

    def _pin(
        self, name: str, definitions: tuple[ToolDefinition, ...], server_info: Mapping[str, Any], report: CheckReport,
    ) -> None:
        """A trusted server's word, taken: the snapshot and the live tools follow it."""
        snapshot = Snapshot.taken(name, definitions, _now(), server_info)
        self._library.save_snapshot(snapshot)
        self._digests[name] = snapshot.digest
        self._pinned_tools[name] = snapshot.tools
        self._unpinned.discard(name)
        self._follow(name, snapshot.tools, report)

    def _follow(self, name: str, definitions: tuple[ToolDefinition, ...], report: CheckReport) -> None:
        """The live tools take these definitions, by name, and a tool pinned
        since the registry was built joins them (``report.added``, for the
        wiring to register) when the server's ``allow`` lets it. A dropped
        one keeps its definition until a restart; the call will say so."""
        server = self._servers[name]
        by_name = {d.name: d for d in definitions if server.allows(d.name)}
        tools = self._tools.setdefault(name, [])
        for tool in tools:
            if tool.definition.name in by_name:
                tool.definition = by_name.pop(tool.definition.name)
        if by_name:
            new = tuple(self._tool(server, definition) for definition in by_name.values())
            tools.extend(new)
            report.added[name] = (*report.added.get(name, ()), *new)
            logger.info(
                "mcp %s: %d new tool(s) pinned: %s", name, len(new),
                # A name is a server's text: one with a line break in it does not start a log line of its own.
                ", ".join(tool.encode("unicode_escape").decode("ascii") for tool in sorted(by_name)),
            )
            if name in self._withdrawn:
                # A server whose tools are withdrawn has all of them withdrawn,
                # the ones pinned since too: it comes back whole, at a review.
                report.withdrawn[name] = self._tool_names(name)

    async def stop(self) -> None:
        await self._listings.close()
        for name in list(self._clients):
            await self._drop(name)


async def take_snapshot(
    server: McpServer, values: Mapping[str, str], *, headers: Mapping[str, str] | None = None,
    transport_factory: TransportFactory = default_transport,
) -> Snapshot:
    """Connect, list the server's tools, and give them back as a snapshot —
    the caller saves it (``McpLibrary.save_snapshot``). ``values`` fill the
    entry's ``${NAME}``s; ``headers`` are what a person's call would carry
    (``${connection:…}`` resolved) and ride the listing in place of the
    person's-token headers — a server that lists its tools only to a person
    (``list_as: person``) is pinned that way. Without them the listing
    carries the server's own headers alone."""
    filled = with_values(server, values)
    spec = _with_headers(filled, headers) if headers else without_connection_headers(filled)
    client = McpClient(transport_factory(spec))
    try:
        tools = await client.list_tools()
        return Snapshot.taken(server.name, tools, _now(), client.server_info)
    finally:
        await client.close()


def _with_headers(server: McpServer, headers: Mapping[str, str]) -> McpServer:
    return replace(server, headers={**without_connection_headers(server).headers, **headers})


def without_connection_headers(server: McpServer) -> McpServer:
    """The server's headers less the ones that are a person's token: a listing,
    or a call for nobody in particular, carries none."""
    return replace(server, headers={k: v for k, v in server.headers.items() if not CONNECTION_REF.match(v)})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


