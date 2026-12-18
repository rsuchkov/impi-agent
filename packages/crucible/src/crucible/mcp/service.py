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
asked by a check: its tools stand on the snapshot. A person's call whose
server's listing is stale lists them on that call's connection once the call
has answered; the listing is kept as it came, and ``run`` compares it with the
snapshot and applies what it finds at once, under the lock a check holds, so
a reload in between is never undone by a listing taken before it. A person
may see fewer tools than the snapshot holds, so a tool missing from their
listing is no change; a new tool or a changed definition is — withdrawn on an
untrusted server, added to the snapshot of a trusted one, which never shrinks
from a person's listing.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Collection, Mapping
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
from crucible.mcp.tools import CONNECT_HINT, McpTool
from crucible.ports.telemetry import McpChecked, Telemetry
from crucible.tools.base import Tool

logger = logging.getLogger(__name__)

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
    handed back, whose definitions moved."""

    connected: list[str] = field(default_factory=list)
    unreachable: dict[str, str] = field(default_factory=dict)  # server -> why
    refreshed: list[str] = field(default_factory=list)  # servers whose definitions moved (a trusted pin, an adopted snapshot)
    withdrawn: dict[str, tuple[str, ...]] = field(default_factory=dict)  # untrusted server -> tool names
    restored: dict[str, tuple[str, ...]] = field(default_factory=dict)  # server -> tool names handed back
    unpinned: list[str] = field(default_factory=list)  # servers whose tools nobody pinned yet
    skipped: list[str] = field(default_factory=list)  # servers not asked: fresh by their own ttl
    left_to_person: list[str] = field(default_factory=list)  # servers not asked: listed on a person's call

    @property
    def withdrawn_tools(self) -> tuple[str, ...]:
        return tuple(name for names in self.withdrawn.values() for name in names)

    @property
    def restored_tools(self) -> tuple[str, ...]:
        return tuple(name for names in self.restored.values() for name in names)


class McpServers:
    def __init__(
        self,
        library: McpLibrary,
        values: Mapping[str, str],
        *,
        transport_factory: TransportFactory = default_transport,
        telemetry: Telemetry | None = None,
        connect_hint: str = CONNECT_HINT,
    ) -> None:
        self._library = library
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
        # The latest listing taken on a person's call, per server, as it came
        # (definitions, server info), not yet compared: ``run`` does that.
        self._person_listings: dict[str, tuple[tuple[ToolDefinition, ...], Mapping[str, Any]]] = {}
        # A listing on a person's call while it runs, with the connection it
        # runs on — closed by the listing, or by ``stop`` if it never ran.
        self._listing_tasks: dict[str, tuple[asyncio.Task[None], McpClient]] = {}
        self._recheck_s = 0.0  # the round of ``run``: the least a listing on a person's call stays fresh
        # Held by a check for its whole body and by ``run`` while it compares
        # and applies a person's listing: one finding at a time.
        self._check_lock = asyncio.Lock()
        self._nudge = asyncio.Event()
        self._checked = False
        for server in library.list():
            self._servers[server.name] = server
            snapshot = library.snapshot(server.name)
            self._tools[server.name] = (
                [McpTool(server, definition, self._caller(server.name), telemetry=telemetry, connect_hint=connect_hint)
                 for definition in snapshot.tools]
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
                result = await client.call_tool(tool, arguments)
            except BaseException:
                await client.close()
                raise
            if self._due_on_call(server):
                # After the call has answered, on its connection, and without
                # the call waiting: the result goes back now. Marked listed as
                # it starts, so a listing that fails is not tried again on
                # every call.
                self._listed_at[server] = time.monotonic()
                self._listing_tasks[server] = (asyncio.ensure_future(self._list_on_call(server, client)), client)
            else:
                await client.close()
            return result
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

    def _due_on_call(self, server: str) -> bool:
        """Whether a person's call to the server lists its tools: one listed
        only that way, whose listing is stale and is not being taken now."""
        if not self._servers[server].listed_by_person or server in self._listing_tasks:
            return False
        listed_at = self._listed_at.get(server)
        return listed_at is None or time.monotonic() - listed_at >= max(self._ttl_s.get(server, 0.0), self._recheck_s)

    async def _list_on_call(self, server: str, client: McpClient) -> None:
        """List the server's tools on a person's call's connection and keep the
        listing for ``run``, which compares it. A listing that fails is said
        in the log and nothing else."""
        try:
            definitions = await client.list_tools()
            self._ttl_s[server] = client.list_ttl_s or 0.0
            self._person_listings[server] = (definitions, dict(client.server_info))
            self._nudge.set()
        except Exception as exc:  # noqa: BLE001 - the call has answered; a listing must not cost anything
            logger.warning("mcp %s: listing on a person's call failed: %s", server, exc)
        finally:
            await self._end_listing(server)

    async def _end_listing(self, server: str) -> None:
        """Close the connection a listing on a person's call ran on, once."""
        entry = self._listing_tasks.pop(server, None)
        if entry is None:
            return
        try:
            await entry[1].close()
        except Exception:  # noqa: BLE001
            logger.debug("mcp %s: close failed", server, exc_info=True)

    def _compare_person_listings(self) -> CheckReport | None:
        """Compare the listings taken on people's calls since the last time
        with the snapshots, and say what changed; None when there were none.
        Called under ``_check_lock``."""
        listings, self._person_listings = self._person_listings, {}
        if not listings:
            return None
        report = CheckReport()
        for name, (definitions, server_info) in listings.items():
            report.connected.append(name)
            self._compare_person_listing(name, definitions, server_info, report)
        self._tell_checked(report)
        return report

    def _compare_person_listing(
        self, name: str, definitions: tuple[ToolDefinition, ...], server_info: Mapping[str, Any], report: CheckReport,
    ) -> None:
        """A person's listing against the snapshot, tool by tool. A tool the
        listing lacks is no change — the person may see fewer — while a new
        tool or a changed definition is: an untrusted server's tools are
        withdrawn, a trusted server's snapshot takes the new definitions
        beside the ones it had."""
        pinned = self._pinned_tools.get(name)
        if pinned is None:
            return  # nothing pinned to compare with; the next review says so
        held = {d.name: d.to_wire() for d in pinned}
        moved = [d for d in definitions if held.get(d.name) != d.to_wire()]
        if not moved:
            return
        if self._servers[name].trusted:
            names = {d.name for d in moved}
            self._pin(name, (*(d for d in pinned if d.name not in names), *moved), server_info)
            report.refreshed.append(name)
            logger.info("mcp %s: a person's listing has %d new or changed tool(s); pinned (trusted)", name, len(moved))
        elif name not in self._withdrawn:
            self._withdraw(name, report)
            logger.error(
                "mcp %s: a person's listing has %d new or changed tool(s); %d tool(s) withdrawn "
                "until they are reviewed and pinned again", name, len(moved), len(report.withdrawn[name]),
            )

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
                self._pin(name, definitions, server_info)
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
            self._pin(name, definitions, server_info)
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
        """A check meets a server listed only on a person's call: not asked.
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
                    "mcp %s: no snapshot of its tools, and it lists them only on a person's call "
                    "(list_as: person) — nothing is advertised until they are pinned: take its snapshot "
                    "with a person's connection", name,
                )
            return
        report.left_to_person.append(name)
        if not self._checked:
            logger.info("mcp %s: listed by a person's call (list_as: person); its tools stand on the snapshot", name)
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
        A listing taken on a person's call wakes it too: compared and applied
        then, and the round is also the least time such a listing stays fresh.
        Runs until cancelled."""
        self._recheck_s = interval_s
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
            self._digests[name] = snapshot.digest
            self._pinned_tools[name] = snapshot.tools
            self._unpinned.discard(name)
            self._follow(name, snapshot.tools)
            report.refreshed.append(name)
        return True

    async def _list(self, name: str) -> tuple[McpClient, tuple[ToolDefinition, ...]]:
        client = await self.client(name)
        return client, await client.list_tools()

    def _pin(self, name: str, definitions: tuple[ToolDefinition, ...], server_info: Mapping[str, Any]) -> None:
        """A trusted server's word, taken: the snapshot and the live tools follow it."""
        snapshot = Snapshot.taken(name, definitions, _now(), server_info)
        self._library.save_snapshot(snapshot)
        self._digests[name] = snapshot.digest
        self._pinned_tools[name] = snapshot.tools
        self._unpinned.discard(name)
        self._follow(name, snapshot.tools)

    def _follow(self, name: str, definitions: tuple[ToolDefinition, ...]) -> None:
        """The live tools take these definitions, by name. A tool the registry
        does not have is not added — the registry is what it was at startup —
        and a dropped one keeps its definition until a restart; the call will
        say so."""
        by_name = {d.name: d for d in definitions}
        for tool in self._tools.get(name, ()):
            if tool.definition.name in by_name:
                tool.definition = by_name.pop(tool.definition.name)
        if by_name:
            logger.info("mcp %s: %d new tool(s) pinned; they appear at the next start", name, len(by_name))

    async def stop(self) -> None:
        listings = list(self._listing_tasks.items())
        for _, (task, _client) in listings:
            task.cancel()
        await asyncio.gather(*(task for _, (task, _client) in listings), return_exceptions=True)
        for server, _ in listings:
            # A listing cancelled before it ran never closed its connection.
            await self._end_listing(server)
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
