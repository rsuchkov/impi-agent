# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A conversation's tools of a server that lists them to a person: the ones
the server lists to the person whose turn it is."""

import dataclasses
import json
from pathlib import Path

import pytest

from crucible import builtin_tools, python_runs
from crucible.config import ToolSettings
from crucible.conversation_profiles import EntitledProfiles, GatewayEntitlements
from crucible.mcp import McpServer, McpServers, PersonListingEntitlements
from crucible.mcp.entitlements import (
    NONE_THEIRS_LINE,
    NOT_ANSWERED_LINE,
    NOT_CONNECTED_LINE,
    NOT_ONE_PERSONS_LINE,
    NOT_REVIEWED_LINE,
    TOKEN_REFUSED_LINE,
)
from crucible.ports.agent import AgentSpec
from crucible.ports.chat.types import ConversationRef, IncomingMessage
from crucible.ports.connections import (
    AccessToken,
    NotConnected,
    ProviderAccount,
    ProviderUnavailable,
    TokenGrant,
)
from crucible.ports.entitlement import Entitlement
from crucible.runtimes.pi.profiles import (
    build_pi_profile,
    narrow_pi_profile,
    with_tool_env,
)
from crucible.testing.mcp_http import ECHO as ECHO_WIRE
from crucible.testing.mcp_http import WIPE as WIPE_WIRE
from crucible.tool_manifests import MANIFEST_ENV
from crucible.tools import ToolWiring
from crucible.tools.registry import build_registry
from tests.test_mcp_service import (  # noqa: I001 - the definitions the wire forms above are
    ECHO,
    GL,
    WIPE,
    _library,
    _PersonOnly,
)

PLAIN = McpServer("plain", url="https://plain.example/mcp")  # the engine lists this one itself
TOOLS = ("read", "mcp__gl__*", "mcp__plain__echo", "ask_user_buttons")


class _Accounts:
    """One person's connections at gitlab: a token, or the way a grant fails."""

    providers: tuple[str, ...] = ("gitlab",)

    def __init__(self, user: str, token: str | Exception) -> None:
        self._user, self._token = user, token
        self.forgotten: list[str] = []

    async def grant(self, provider: str) -> TokenGrant:
        if isinstance(self._token, Exception):
            raise self._token
        return TokenGrant(provider, AccessToken(self._token), ProviderAccount(self._user, self._user), "c1", 1)

    async def forget(self, grant: TokenGrant) -> None:
        self.forgotten.append(grant.token.reveal())

    async def account(self, provider: str) -> ProviderAccount | None:
        return None


class _Rig:
    def __init__(self, tmp_path: Path, listed: dict[str, list[dict]], *, tools: tuple[str, ...] = TOOLS,
                 list_fails: bool = False, **source) -> None:
        library = _library(tmp_path, GL, PLAIN, pinned={"gl": [ECHO, WIPE], "plain": [ECHO]})
        self.opened: list[_PersonOnly] = []

        def factory(server: McpServer) -> _PersonOnly:
            self.opened.append(_PersonOnly(server, listed if server.name == "gl" else [ECHO_WIRE], needs=None, list_fails=list_fails))
            return self.opened[-1]

        self.servers = McpServers(library, {}, transport_factory=factory)  # pyright: ignore[reportArgumentType]
        self.spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path, tools=tools)
        self.accounts: dict[str, _Accounts | None] = {
            "ann": _Accounts("ann", "ann"), "bob": _Accounts("bob", "bob"),
            "cy": _Accounts("cy", NotConnected("u", "gitlab")), "task": None,
        }
        self.source = PersonListingEntitlements(
            self.servers, lambda name: self.spec if name == "assistant" else None,
            lambda agent, msg: self.accounts[msg.user_id], **source,
        )

    def lists(self) -> int:
        return sum(t.methods.count("tools/list") for t in self.opened if "Authorization" in t.headers)


def _msg(user: str, *, kind: str = "dm") -> IncomingMessage:
    return IncomingMessage(ref=ConversationRef("c", f"c-{user}", "m"), text="hi", user_id=user, username=user, kind=kind, gateway="slack")


LISTED = {"Bearer ann": [ECHO_WIRE, WIPE_WIRE], "Bearer bob": [ECHO_WIRE], "Bearer dee": []}


async def test_each_persons_conversation_has_the_tools_the_server_lists_them(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, LISTED)
    ann = await rig.source.entitlement("assistant", _msg("ann"))
    # Everything the server has pinned is hers: the agent's own list stands, pattern and all.
    assert ann == Entitlement()
    bob = await rig.source.entitlement("assistant", _msg("bob"))
    # The server's tools spelled out, less what it does not give him; every other entry as it was.
    assert bob.tools == ("read", "mcp__gl__echo", "mcp__plain__echo", "ask_user_buttons") and bob.instructions == ""
    assert rig.lists() == 2
    await rig.source.entitlement("assistant", _msg("bob"))
    assert rig.lists() == 2  # his next turn reads the listing kept
    await rig.servers.stop()


async def test_the_conversations_process_is_told_of_and_served_only_the_persons_tools(tmp_path: Path) -> None:
    """Through the profile a turn runs with: the manifest the process
    advertises from and the tool server's door say what the listing said."""
    rig = _Rig(tmp_path, LISTED)
    wiring = ToolWiring(
        ToolSettings(enabled=True, server_host="127.0.0.1", server_port=0, max_grant_s=900),
        registry=build_registry(builtin_tools, python_runs, rig.servers.registry_tools()), data_dir=str(tmp_path), interactivity_on=True,
        confirmations_on=True, connections_on=True,
    )
    wiring.enroll(rig.spec, None)
    base = with_tool_env(build_pi_profile(rig.spec), wiring.profile_env(rig.spec))
    profiles = EntitledProfiles(wiring, narrow_pi_profile, spec_of=lambda name: rig.spec)
    for user, theirs in (("ann", ["mcp__gl__echo", "mcp__gl__wipe"]), ("bob", ["mcp__gl__echo"])):
        entitlement = await rig.source.entitlement("assistant", _msg(user))
        built = profiles.build("assistant", base, entitlement, f"assistant--{user}", gateway="slack").profile
        advertised = [entry["name"] for entry in json.loads(Path(built.env_files[MANIFEST_ENV]).read_text())]  # type: ignore[attr-defined]
        assert [name for name in advertised if name.startswith("mcp__gl__")] == theirs
        assert "mcp__plain__echo" in advertised and "ask_user_buttons" in advertised
        assert {n for n in wiring.conversation_tools("assistant", f"assistant--{user}") if n.startswith("mcp__gl__")} == set(theirs)
    await rig.servers.stop()


async def test_a_person_with_no_account_connected_has_none_of_the_tools_and_the_model_is_told_how_to_connect(
    tmp_path: Path,
) -> None:
    rig = _Rig(tmp_path, LISTED, connect_hint="Send them to /accounts.")
    got = await rig.source.entitlement("assistant", _msg("cy"))
    assert got.tools == ("read", "mcp__plain__echo", "ask_user_buttons")
    assert got.instructions == NOT_CONNECTED_LINE.format(server="gl", provider="gitlab", connect_hint="Send them to /accounts")
    assert got.instructions.endswith("acts as them at. Send them to /accounts.") and rig.lists() == 0
    await rig.servers.stop()


@pytest.mark.parametrize(
    ("user", "listed", "fails", "note"),
    [
        ("ann", {"Bearer ann": []}, False, NONE_THEIRS_LINE),
        ("ann", {"Bearer ann": [{"name": "grep", "description": "Greps.", "inputSchema": {"type": "object"}}]}, False, NOT_REVIEWED_LINE),
        ("ann", {"Bearer nobody": []}, False, TOKEN_REFUSED_LINE),
        ("ann", LISTED, True, NOT_ANSWERED_LINE),
        ("dan", LISTED, False, NOT_ANSWERED_LINE),
    ],
    ids=["none listed", "none reviewed", "token refused", "no answer", "provider down"],
)
async def test_a_server_none_of_whose_tools_a_person_has_is_named_to_the_model_with_the_reason(
    tmp_path: Path, user: str, listed, fails: bool, note: str,
) -> None:
    rig = _Rig(tmp_path, listed, list_fails=fails)
    rig.accounts["dan"] = _Accounts("dan", ProviderUnavailable("gitlab is down"))
    got = await rig.source.entitlement("assistant", _msg(user))
    assert got.tools == ("read", "mcp__plain__echo", "ask_user_buttons")
    assert got.instructions == note.format(server="gl", provider="gitlab")
    account = rig.accounts[user]
    assert account is not None
    # A token turned down ends the connection it came from, as a call's 401 does.
    assert account.forgotten == (["ann"] if note is TOKEN_REFUSED_LINE else [])
    await rig.servers.stop()


async def test_a_conversation_several_people_share_has_none_and_one_kept_per_author_has_its_authors(
    tmp_path: Path,
) -> None:
    rig = _Rig(tmp_path, LISTED)
    shared = await rig.source.entitlement("assistant", _msg("ann", kind="thread"))
    assert shared.tools == ("read", "mcp__plain__echo", "ask_user_buttons")
    assert shared.instructions == NOT_ONE_PERSONS_LINE.format(server="gl") and rig.lists() == 0
    # The application's keying keeps a thread per author: that conversation is one person's own.
    per_author = _Rig(tmp_path / "per-author", LISTED, one_persons=lambda agent, msg: True)
    assert (await per_author.source.entitlement("assistant", _msg("bob", kind="thread"))).tools == (
        "read", "mcp__gl__echo", "mcp__plain__echo", "ask_user_buttons",
    )
    await rig.servers.stop()
    await per_author.servers.stop()


async def test_a_turn_that_acts_for_nobody_has_none_and_nothing_is_said_of_it(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, LISTED)
    got = await rig.source.entitlement("assistant", _msg("task"))
    assert got.tools == ("read", "mcp__plain__echo", "ask_user_buttons") and got.instructions == "" and rig.lists() == 0
    await rig.servers.stop()


async def test_an_agent_that_names_none_of_the_servers_tools_asks_nothing(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, LISTED, tools=("read", "mcp__plain__*"))
    assert await rig.source.entitlement("assistant", _msg("bob")) == Entitlement()
    assert await rig.source.entitlement("nobody", _msg("bob")) == Entitlement()  # no such agent: nothing to narrow
    assert rig.opened == []
    await rig.servers.stop()


class _Application:
    """The application's own source: what it was handed, and its answer."""

    def __init__(self, answer: Entitlement) -> None:
        self.answer = answer
        self.asked: list[tuple[str, ...] | None] = []

    async def entitlement(self, agent: str, msg: IncomingMessage, *, tools=None) -> Entitlement:
        self.asked.append(tuple(tools) if tools is not None else None)
        return self.answer


async def test_the_application_is_handed_what_the_person_has_and_narrows_it_further(tmp_path: Path) -> None:
    application = _Application(Entitlement(
        tools=("read", "mcp__gl__echo", "mcp__gl__wipe"), instructions="Team rules.", deferred=("mcp__gl__echo",),
        agents=("helper",), model="openai/gpt",
    ))
    rig = _Rig(tmp_path, LISTED, inner=application)
    bob = await rig.source.entitlement("assistant", _msg("bob"))
    assert application.asked == [("read", "mcp__gl__echo", "mcp__plain__echo", "ask_user_buttons")]
    # The application cannot give back what the server does not give him.
    assert bob.tools == ("read", "mcp__gl__echo")
    assert (bob.instructions, bob.deferred, bob.agents, bob.model) == ("Team rules.", ("mcp__gl__echo",), ("helper",), "openai/gpt")
    cy = await rig.source.entitlement("assistant", _msg("cy"))
    assert cy.tools == ("read",) and cy.instructions.startswith("Team rules.\n\nThe gl tools are not offered")
    ann = await rig.source.entitlement("assistant", _msg("ann"))
    assert application.asked[-1] is None and ann.tools == ("read", "mcp__gl__echo", "mcp__gl__wipe")
    await rig.servers.stop()


async def test_behind_the_gateways_rule_the_ceiling_it_sets_is_what_is_narrowed(tmp_path: Path) -> None:
    rig = _Rig(tmp_path, LISTED)
    rig.spec = dataclasses.replace(rig.spec, tools_by_gateway=(("slack", ("read", "mcp__gl__*")),))
    source = GatewayEntitlements(lambda name: rig.spec, inner=rig.source)
    assert (await source.entitlement("assistant", _msg("bob"))).tools == ("read", "mcp__gl__echo")
    cy = await source.entitlement("assistant", _msg("cy"))
    assert cy.tools == ("read",) and "has not connected their gitlab account" in cy.instructions
    await rig.servers.stop()


async def test_a_source_that_cannot_tell_leaves_the_turn_without_the_servers_tools(tmp_path: Path, caplog) -> None:
    rig = _Rig(tmp_path, LISTED)

    def broken(agent: str, msg: IncomingMessage):
        raise RuntimeError("the application's rule broke")

    rig.source._connections_of = broken  # noqa: SLF001 - the rule fails mid-flight
    got = await rig.source.entitlement("assistant", _msg("ann"))
    assert got.tools == ("read", "mcp__plain__echo", "ask_user_buttons")
    assert got.instructions == NOT_ANSWERED_LINE.format(server="gl")
    assert any("could not tell which of its tools a person has" in r.getMessage() for r in caplog.records)
    await rig.servers.stop()
