# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a server that lists its tools to a person (``list_as: person``) lists
to each one: taken with their own token before a turn of theirs, and kept for
a while.

A server of this kind answers nobody without a person's token and may give
different people different tools — a gateway in front of several backends,
each open to some. The snapshot says what its tools are; a person's listing
says which of them are theirs. ``PersonListings`` holds the latest listing per
server and person — who a person is being their accounts at the providers the
server's headers name — takes one when there is none or it has gone stale,
once however many turns ask at the same moment, and gives the last one back
when the server does not answer in time. What a listing means — which of its
tools stand on the snapshot — is ``McpServers``', handed in as ``shown``.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from crucible.mcp.library import McpConfigError
from crucible.mcp.protocol import REFUSED, McpError, ToolDefinition
from crucible.ports.connections import TokenGrant

logger = logging.getLogger(__name__)

# How long a turn waits for a person's listing before it goes on without one.
LISTING_TIMEOUT_S = 5.0
# How long a listing stands when the server names no longer time of its own.
LISTING_FRESH_S = 300.0
# How long a server that did not answer is left alone before it is asked again:
# every turn of the person would otherwise wait out the timeout.
LISTING_RETRY_S = 60.0
# How long a listing a turn stopped waiting for may go on before it is given up.
_TAKE_MAX_S = 60.0
# How many listings are kept: past it the ones longest kept go.
LISTINGS_KEPT_MAX = 2000

# One person at one server: the server, and at each provider its headers name
# their account and the connection it was read from.
ListedPerson = tuple[str, tuple[tuple[str, str, str], ...]]
# A server's tools as it listed them to a person, what it said of itself, and
# how long the listing is good for by its own word (seconds; None = unsaid).
ServerListing = tuple[tuple[ToolDefinition, ...], Mapping[str, Any], float | None]


@dataclass(frozen=True)
class PersonListing:
    """What a server lists to one person, as far as the engine knows.
    ``tools``: the server's own names for the tools it listed them that the
    engine takes — pinned, and allowed; None when it has never answered for
    them. ``refused``: the server turned their token down (401) — the
    connection it came from is over, which is the caller's to act on.
    ``unreviewed``: it listed them tools that are not pinned as listed, and
    so wait for a review; with no ``tools`` at all, that is why."""

    tools: frozenset[str] | None
    refused: bool = False
    unreviewed: bool = False


@dataclass
class _Kept:
    listing: PersonListing
    taken_at: float
    fresh_s: float


def listed_person(server: str, grants: Sequence[TokenGrant]) -> ListedPerson:
    """Who a listing is for: the server and the person's connection at each
    provider — the same whichever token of that connection carried it (a
    renewed one), another after they connect again. The connection is named
    beside the account so that two people are never one key, whatever a
    provider calls an account."""
    return server, tuple(sorted((grant.provider, grant.account.id, grant.connect_id) for grant in grants))


class PersonListings:
    def __init__(
        self,
        take: Callable[[str, Mapping[str, str]], Awaitable[ServerListing]],
        shown: Callable[[str, tuple[ToolDefinition, ...], Mapping[str, Any]], Awaitable[PersonListing]],
        *,
        timeout_s: float = LISTING_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
        kept_max: int = LISTINGS_KEPT_MAX,
    ) -> None:
        self._take = take  # list a server's tools with a person's headers
        self._shown = shown  # what of a listing the person is shown
        self._timeout_s = timeout_s
        self._clock = clock
        self._kept_max = kept_max
        self._kept: dict[ListedPerson, _Kept] = {}
        # The listing being taken for a person, for whoever asks meanwhile. One
        # that was forgotten while it was taken is no longer here: it finishes
        # for those who wait on it and is not kept — the server moved under it.
        self._taking: dict[ListedPerson, asyncio.Task[PersonListing]] = {}
        self._running: set[asyncio.Task[PersonListing]] = set()  # every listing in flight, held until it is done

    async def listed_to(self, who: ListedPerson, headers: Mapping[str, str]) -> PersonListing:
        """The person's listing: the one kept while it is fresh, else a new
        one — taken once for everyone who asks meanwhile, and waited for no
        longer than the timeout: past it the caller goes on with the listing
        the person had, and the one being taken is kept when it lands."""
        kept = self._kept.get(who)
        if kept is not None and self._clock() - kept.taken_at < kept.fresh_s:
            return kept.listing
        taking = self._taking.get(who)
        if taking is None:
            taking = self._taking[who] = asyncio.ensure_future(self._take_and_keep(who, headers))
            self._running.add(taking)
            taking.add_done_callback(lambda done: self._taken(who, done))
        try:
            # Shielded: a turn that stops waiting, or is cancelled, must not
            # take the listing away from the other turns waiting for it.
            return await asyncio.wait_for(asyncio.shield(taking), self._timeout_s)
        except TimeoutError:
            return self._unanswered(who, "no answer in time")

    def forget(self, who: ListedPerson) -> None:
        """The person's listing is no longer what the server would say: the
        next turn of theirs takes it anew — not the one being taken now."""
        self._kept.pop(who, None)
        self._taking.pop(who, None)

    def forget_server(self, server: str) -> None:
        """Nobody's listing of the server stands: what its tools are changed."""
        for held in (self._kept, self._taking):
            for who in [who for who in held if who[0] == server]:
                del held[who]

    async def close(self) -> None:
        """Give up the listings being taken: the service is stopping."""
        running = list(self._running)
        for taking in running:
            taking.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    def _taken(self, who: ListedPerson, done: asyncio.Task[PersonListing]) -> None:
        self._running.discard(done)
        if self._taking.get(who) is done:
            del self._taking[who]
        if not done.cancelled() and done.exception() is not None:
            # Read here, so that a listing nobody waited out says why it failed.
            logger.warning("mcp %s: listing its tools to a person failed", who[0], exc_info=done.exception())

    async def _take_and_keep(self, who: ListedPerson, headers: Mapping[str, str]) -> PersonListing:
        server = who[0]
        me = asyncio.current_task()

        def not_forgotten() -> bool:
            return self._taking.get(who) is me  # still the listing being taken for them

        try:
            definitions, server_info, ttl_s = await asyncio.wait_for(self._take(server, headers), _TAKE_MAX_S)
        except Exception as exc:  # noqa: BLE001 - whatever a server's answer breaks on, the turn goes on without its tools
            if isinstance(exc, McpError) and exc.code == REFUSED and exc.status == 401:
                # Their token, turned down: nothing of theirs stands on it.
                self._kept.pop(who, None)
                logger.info("mcp %s: turned a person's token down as it listed its tools", server)
                return PersonListing(None, refused=True)
            if isinstance(exc, McpError) and exc.code == REFUSED and exc.status == 403:
                # A live token the server lets list nothing: none are theirs.
                logger.info("mcp %s: lets a person list none of its tools (403)", server)
                listing = PersonListing(frozenset())
                if not_forgotten():
                    self._keep(who, listing, LISTING_FRESH_S)
                return listing
            if isinstance(exc, TimeoutError):
                why = "no answer in time"
            elif isinstance(exc, (McpError, McpConfigError, OSError)):
                why = str(exc)
            else:
                why = f"its answer could not be read: {type(exc).__name__}: {exc}"
            return self._unanswered(who, why, keep=not_forgotten())
        listing = await self._shown(server, definitions, server_info)
        if not_forgotten():
            self._keep(who, listing, max(ttl_s or 0.0, LISTING_FRESH_S))
        return listing

    def _unanswered(self, who: ListedPerson, why: str, *, keep: bool = True) -> PersonListing:
        """The server did not list: the person's last listing stands, when
        they had one, and the server is left alone for a while."""
        last = self._kept.get(who)
        listing = PersonListing(last.listing.tools, unreviewed=last.listing.unreviewed) if last is not None else PersonListing(None)
        logger.warning(
            "mcp %s: did not list its tools to a person (%s); %s", who[0], why[:300],
            "their last listing stands" if listing.tools is not None else "none of its tools are theirs meanwhile",
        )
        if keep:
            self._keep(who, listing, LISTING_RETRY_S)
        return listing

    def _keep(self, who: ListedPerson, listing: PersonListing, fresh_s: float) -> None:
        self._kept.pop(who, None)
        while len(self._kept) >= self._kept_max:
            del self._kept[next(iter(self._kept))]  # the one longest kept: a dict keeps the order things were put in
        self._kept[who] = _Kept(listing, self._clock(), fresh_s)
