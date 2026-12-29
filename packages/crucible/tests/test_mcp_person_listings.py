# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The listings a server gives each person, kept a while: when one is taken
anew, what stands when the server does not answer, and what forgets one."""

import asyncio
from collections.abc import Mapping

import pytest

from crucible.mcp.person_listings import (
    LISTING_FRESH_S,
    LISTING_RETRY_S,
    PersonListing,
    PersonListings,
)
from crucible.mcp.protocol import REFUSED, UNREACHABLE, McpError, ToolDefinition

ECHO = ToolDefinition.from_wire({"name": "echo", "description": "Echoes.", "inputSchema": {"type": "object"}})
ANN = ("gl", (("gitlab", "1", "c1"),))
BOB = ("gl", (("gitlab", "2", "c2"),))


class _Server:
    """What stands behind ``PersonListings``: a listing per call, as the test
    sets it — an answer, an error, a wait — and a clock the test moves."""

    def __init__(self, *, ttl_s: float | None = None, timeout_s: float = 5.0) -> None:
        self.now = 1000.0
        self.takes: list[str] = []
        self.fails: Exception | None = None
        self.blocks: asyncio.Event | None = None
        self.closing_s = 0.0  # how long the connection takes to close once the listing is given up
        self.ttl_s = ttl_s
        self.listings = PersonListings(self._take, self._shown, timeout_s=timeout_s, clock=lambda: self.now)

    async def _take(self, server: str, headers: Mapping[str, str]):
        self.takes.append(headers["Authorization"])
        try:
            if self.blocks is not None:
                await self.blocks.wait()
            if self.fails is not None:
                raise self.fails
            return (ECHO,), {}, self.ttl_s
        finally:
            if self.closing_s:
                await asyncio.sleep(self.closing_s)

    async def _shown(self, server: str, definitions, server_info) -> PersonListing:
        return PersonListing(frozenset(d.name for d in definitions))

    async def listed(self, who=ANN, token: str = "ann") -> PersonListing:
        return await self.listings.listed_to(who, {"Authorization": token})


async def test_a_listing_is_kept_while_fresh_and_per_person() -> None:
    server = _Server()
    assert (await server.listed()).tools == {"echo"} and (await server.listed()).tools == {"echo"}
    assert (await server.listed(BOB, "bob")).tools == {"echo"}
    assert server.takes == ["ann", "bob"]
    server.now += LISTING_FRESH_S - 1
    await server.listed()
    assert server.takes == ["ann", "bob"]
    server.now += 2
    await server.listed()
    assert server.takes == ["ann", "bob", "ann"]


async def test_a_servers_longer_ttl_is_the_listings() -> None:
    server = _Server(ttl_s=LISTING_FRESH_S * 4)
    await server.listed()
    server.now += LISTING_FRESH_S * 3
    await server.listed()
    assert server.takes == ["ann"]
    brief = _Server(ttl_s=1.0)  # a shorter one does not make every turn list
    await brief.listed()
    brief.now += LISTING_FRESH_S - 1
    await brief.listed()
    assert brief.takes == ["ann"]


async def test_a_server_that_does_not_list_leaves_a_person_their_last_listing(caplog) -> None:
    """No answer: the listing they had stands; with none, they have no tools of
    the server's — and it is left alone for a while, not asked every turn."""
    server = _Server()
    await server.listed()
    server.fails = McpError(UNREACHABLE, "the listing broke")
    server.now += LISTING_FRESH_S + 1
    assert (await server.listed()).tools == {"echo"}  # the last one stands
    assert (await server.listed(BOB, "bob")).tools is None  # never listed: nothing of theirs
    assert server.takes == ["ann", "ann", "bob"]
    await server.listed()
    assert server.takes == ["ann", "ann", "bob"]  # left alone meanwhile
    server.now += LISTING_RETRY_S + 1
    server.fails = None
    assert (await server.listed(BOB, "bob")).tools == {"echo"}
    said = [r.getMessage() for r in caplog.records]
    assert "mcp gl: did not list its tools to a person (the listing broke); their last listing stands" in said
    assert "mcp gl: did not list its tools to a person (the listing broke); none of its tools are theirs meanwhile" in said


@pytest.mark.parametrize(("status", "refused", "tools"), [(401, True, None), (403, False, frozenset())])
async def test_a_token_turned_down_is_a_refusal_and_a_live_one_let_list_nothing_has_none(status, refused, tools) -> None:
    server = _Server()
    await server.listed()
    server.fails = McpError(REFUSED, str(status), status=status)
    server.now += LISTING_FRESH_S + 1
    listing = await server.listed()
    assert (listing.refused, listing.tools) == (refused, tools)  # the listing they had does not stand on either


async def test_the_wait_is_bounded_whatever_the_connection_takes_to_close() -> None:
    """The turn goes on at the timeout; the listing, and its connection's
    close, finish behind it — and the next turn does not wait again."""
    server = _Server(timeout_s=0.05)
    server.blocks = asyncio.Event()
    server.closing_s = 0.5
    started = asyncio.get_running_loop().time()
    listing = await server.listed()
    assert listing.tools is None and asyncio.get_running_loop().time() - started < 0.4
    assert (await server.listed()).tools is None and server.takes == ["ann"]  # left alone, not waited for again
    server.blocks.set()
    for _ in range(300):
        if (await server.listed()).tools is not None:
            break
        await asyncio.sleep(0.01)
    assert (await server.listed()).tools == {"echo"} and server.takes == ["ann"]  # kept when it landed


async def test_a_listing_forgotten_while_it_is_taken_is_not_kept() -> None:
    """A call said the listing moved while another turn was taking it: that
    turn has its answer, and the next one asks again."""
    server = _Server()
    server.blocks = asyncio.Event()
    asking = asyncio.create_task(server.listed())
    while not server.takes:
        await asyncio.sleep(0)
    server.listings.forget(ANN)
    # Their next turn does not join the listing begun before the call: it asks anew.
    again = asyncio.create_task(server.listed())
    while len(server.takes) < 2:
        await asyncio.sleep(0)
    server.blocks.set()
    assert (await asking).tools == {"echo"} and (await again).tools == {"echo"}
    await server.listed()
    assert server.takes == ["ann", "ann"]  # the second one is the one kept
    server.listings.forget_server("gl")
    await server.listed()
    await server.listed(BOB, "bob")
    assert server.takes == ["ann", "ann", "ann", "bob"]


@pytest.mark.parametrize("fails", [McpError(REFUSED, "403", status=403), McpError(UNREACHABLE, "down")], ids=["403", "down"])
async def test_what_a_forgotten_listing_ends_with_is_not_kept_either(fails) -> None:
    server = _Server()
    server.blocks = asyncio.Event()
    server.fails = fails
    asking = asyncio.create_task(server.listed())
    while not server.takes:
        await asyncio.sleep(0)
    server.listings.forget(ANN)
    server.blocks.set()
    await asking
    server.fails = None
    assert (await server.listed()).tools == {"echo"} and server.takes == ["ann", "ann"]


async def test_an_answer_that_cannot_be_read_is_no_answer_and_the_server_is_left_alone_a_while(caplog) -> None:
    server = _Server()
    server.fails = ValueError("inputSchema: not an object")
    assert (await server.listed()).tools is None
    assert (await server.listed()).tools is None and server.takes == ["ann"]  # not asked again at every turn
    assert "its answer could not be read: ValueError: inputSchema: not an object" in caplog.text


async def test_tools_that_waited_for_a_review_still_do_while_the_server_does_not_answer() -> None:
    server = _Server()

    async def none_reviewed(name: str, definitions, server_info) -> PersonListing:
        return PersonListing(frozenset(), unreviewed=True)

    listings = PersonListings(server._take, none_reviewed, clock=lambda: server.now)
    assert (await listings.listed_to(ANN, {"Authorization": "ann"})).unreviewed
    server.fails = McpError(UNREACHABLE, "down")
    server.now += LISTING_FRESH_S + 1
    listing = await listings.listed_to(ANN, {"Authorization": "ann"})
    assert listing.tools == frozenset() and listing.unreviewed  # the reason it has none is the one it had


async def test_closing_gives_up_the_listings_being_taken() -> None:
    server = _Server(timeout_s=0.01)
    server.blocks = asyncio.Event()
    assert (await server.listed()).tools is None  # the turn went on; the listing is still being taken
    await server.listings.close()
    assert not [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]


async def test_a_turn_cancelled_while_it_waits_leaves_the_listing_to_the_others() -> None:
    server = _Server()
    server.blocks = asyncio.Event()
    asking = [asyncio.create_task(server.listed()) for _ in range(3)]
    while not server.takes:
        await asyncio.sleep(0)
    asking[0].cancel()
    server.blocks.set()
    answers = await asyncio.gather(*asking, return_exceptions=True)
    assert isinstance(answers[0], asyncio.CancelledError)
    assert [a.tools for a in answers[1:]] == [{"echo"}] * 2 and server.takes == ["ann"]  # type: ignore[union-attr]


async def test_the_listings_kept_are_bounded() -> None:
    server = _Server()
    people = [("gl", (("gitlab", str(i), f"c{i}"),)) for i in range(5)]
    listings = PersonListings(server._take, server._shown, clock=lambda: server.now, kept_max=3)
    for who in people:
        await listings.listed_to(who, {"Authorization": who[1][0][1]})
    await listings.listed_to(people[4], {"Authorization": "4"})  # kept
    await listings.listed_to(people[0], {"Authorization": "0"})  # the longest kept went: asked again
    assert server.takes == ["0", "1", "2", "3", "4", "0"]
