# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A conversation's profile: the agent's, narrowed and extended by what the
application says the conversation may do."""

import dataclasses
import json
from pathlib import Path

import pytest

from crucible import builtin_tools, python_runs
from crucible.config import ToolSettings
from crucible.conversation_profiles import EntitledProfiles
from crucible.ports.agent import AgentSpec
from crucible.ports.agent.runtime import MODEL_PROXY_ENV
from crucible.ports.agent.spec import ModelOption
from crucible.ports.entitlement import Entitlement, ModelNotAllowed
from crucible.ports.turn import connection_credential
from crucible.runtimes.pi.profiles import (
    PiProfile,
    build_pi_profile,
    narrow_pi_profile,
    with_tool_env,
)
from crucible.tool_manifests import MANIFEST_ENV
from crucible.tools import ToolWiring
from crucible.tools.registry import build_registry


def _wiring(tmp_path: Path, *, enabled: bool = True, model_proxy_enabled: bool = False) -> tuple[ToolWiring, AgentSpec]:
    wiring = ToolWiring(
        ToolSettings(enabled=enabled, server_host="127.0.0.1", server_port=8422, max_grant_s=900, model_proxy_enabled=model_proxy_enabled),
        registry=build_registry(builtin_tools, python_runs), data_dir=str(tmp_path), interactivity_on=True,
    )
    spec = AgentSpec(
        name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path,
        tools=("read", "bash", "ask_user_buttons", "open_form"),
    )
    wiring.enroll(spec, None)
    return wiring, spec


def _agent_profile(wiring: ToolWiring, spec: AgentSpec) -> PiProfile:
    base = dataclasses.replace(build_pi_profile(spec), append_system_prompt="Answer in Markdown.")
    return with_tool_env(base, wiring.profile_env(spec))


def test_a_narrower_entitlement_narrows_the_allowlist_the_manifest_and_the_servers_door(
    tmp_path: Path,
) -> None:
    wiring, spec = _wiring(tmp_path)
    base = _agent_profile(wiring, spec)

    built = EntitledProfiles(wiring, narrow_pi_profile).build(
        "assistant", base, Entitlement(tools=("read", "ask_user_buttons", "not_the_agents"), instructions=""),
        "assistant--dm1",
    )
    assert (built.model, built.credential) == ("", "platform")  # the agent's own, as the deployment sets it
    scoped = built.profile

    assert isinstance(scoped, PiProfile)
    # --tools: built-ins included, in the agent's order, the agent's list the ceiling.
    assert scoped.tools == ("read", "ask_user_buttons")
    # The manifest is the conversation's own, and lists only its typed tools.
    manifest = Path(scoped.env_files[MANIFEST_ENV])
    assert manifest == (tmp_path / "tool-manifests" / "assistant" / "assistant--dm1.json").resolve()
    assert [entry["name"] for entry in json.loads(manifest.read_text())] == ["ask_user_buttons"]
    assert manifest.stat().st_mode & 0o777 == 0o600
    # ...and the server's second door says the same.
    assert wiring.session_allowlists["assistant--dm1"] == frozenset({"ask_user_buttons"})
    # The rest of the env — the token — is the agent's as before.
    assert scoped.env == base.env


def test_instructions_follow_the_agents_appended_prompt_as_trusted_text(tmp_path: Path) -> None:
    wiring, spec = _wiring(tmp_path)
    base = _agent_profile(wiring, spec)

    scoped = EntitledProfiles(wiring, narrow_pi_profile).build(
        "assistant", base, Entitlement(instructions="  The person is a project admin.\n"), "assistant--dm1"
    ).profile

    assert isinstance(scoped, PiProfile)
    assert scoped.append_system_prompt == "Answer in Markdown.\n\nThe person is a project admin."
    # Tools untouched when the entitlement names none: the agent's list, the
    # agent's manifest, no door of its own at the server.
    assert scoped.tools == base.tools
    assert scoped.env_files == base.env_files
    assert "assistant--dm1" not in wiring.session_allowlists


def test_the_default_entitlement_gives_the_agents_profile_back_and_clears_the_door(
    tmp_path: Path,
) -> None:
    wiring, spec = _wiring(tmp_path)
    base = _agent_profile(wiring, spec)
    profiles = EntitledProfiles(wiring, narrow_pi_profile)
    profiles.build("assistant", base, Entitlement(tools=("read",)), "assistant--dm1")
    assert "assistant--dm1" in wiring.session_allowlists

    back = profiles.build("assistant", base, Entitlement(), "assistant--dm1").profile

    assert back == base  # the same profile, so the runtime keeps the process it has
    assert "assistant--dm1" not in wiring.session_allowlists


def test_no_tool_at_all_is_an_empty_set_not_the_agents(tmp_path: Path) -> None:
    wiring, spec = _wiring(tmp_path)
    base = _agent_profile(wiring, spec)

    scoped = EntitledProfiles(wiring, narrow_pi_profile).build("assistant", base, Entitlement(tools=()), "assistant--dm1").profile

    assert isinstance(scoped, PiProfile)
    assert scoped.tools == ()
    assert wiring.session_allowlists["assistant--dm1"] == frozenset()
    assert json.loads(Path(scoped.env_files[MANIFEST_ENV]).read_text()) == []


def test_with_tools_off_an_entitlement_still_narrows_the_runtimes_own_tools(tmp_path: Path) -> None:
    wiring, spec = _wiring(tmp_path, enabled=False)
    base = with_tool_env(build_pi_profile(spec), wiring.profile_env(spec))

    scoped = EntitledProfiles(wiring, narrow_pi_profile).build("assistant", base, Entitlement(tools=("bash",)), "assistant--dm1").profile

    assert isinstance(scoped, PiProfile)
    assert scoped.tools == ("bash",)
    assert scoped.env_files == {}  # no manifest when there is no registry
    assert scoped.env == base.env  # AGENT_NAME survives, as add_env promises
    assert wiring.session_allowlists == {}


def test_a_scoped_profile_is_the_same_object_turn_after_turn(tmp_path: Path) -> None:
    # The runtime compares profiles to decide whether to restart a process:
    # the same entitlement must give an equal profile, or every turn restarts.
    wiring, spec = _wiring(tmp_path)
    base = _agent_profile(wiring, spec)
    profiles = EntitledProfiles(wiring, narrow_pi_profile)
    entitlement = Entitlement(tools=("read", "open_form"), instructions="Be brief.")

    first = profiles.build("assistant", base, entitlement, "assistant--dm1").profile
    second = profiles.build("assistant", base, entitlement, "assistant--dm1").profile

    assert first == second


async def test_the_gateway_source_entitles_a_conversation_to_what_its_gateway_may_use(tmp_path: Path) -> None:
    """``GatewayEntitlements`` reads the agent's own ``tools_by_gateway``: the
    gateway's list for a message through it, the agent's own elsewhere; with an
    inner source (the application's), the tools both allow and the inner's
    instructions. Through ``EntitledProfiles`` the Slack conversation's profile
    is the narrowed one."""
    from crucible.conversation_profiles import GatewayEntitlements
    from crucible.ports.chat.types import ConversationRef, IncomingMessage

    wiring, spec = _wiring(tmp_path)
    spec = dataclasses.replace(spec, tools_by_gateway=(("slack", ("read", "ask_user_buttons")),))
    source = GatewayEntitlements(lambda name: spec if name == "assistant" else None)

    def msg(gateway: str) -> IncomingMessage:
        return IncomingMessage(
            ref=ConversationRef(channel_id="c", conversation_id="c", message_id="m", thread_root_id=""),
            text="hi", user_id="u1", username="u", gateway=gateway,
        )

    assert (await source.entitlement("assistant", msg("slack"))).tools == ("read", "ask_user_buttons")
    assert (await source.entitlement("assistant", msg("mattermost"))).tools is None  # the agent's own
    assert (await source.entitlement("other", msg("slack"))).tools is None  # not an agent of ours: imposes nothing

    class Inner:
        def __init__(self) -> None:
            self.ceilings: list = []

        async def entitlement(self, agent: str, msg: IncomingMessage, *, tools=None) -> Entitlement:
            self.ceilings.append(tools)
            # An application writes its instructions for the tools that will be there.
            allowed = [t for t in ("read", "bash") if tools is None or t in tools]
            return Entitlement(tools=tuple(allowed), instructions=f"You may use: {', '.join(allowed)}.")

    inner = Inner()
    joined = await GatewayEntitlements(lambda _: spec, inner=inner).entitlement("assistant", msg("slack"))
    assert inner.ceilings == [("read", "ask_user_buttons")]  # the inner was told what the gateway leaves
    assert joined == Entitlement(tools=("read",), instructions="You may use: read.")  # and wrote for it
    on_mm = await GatewayEntitlements(lambda _: spec, inner=inner).entitlement("assistant", msg("mattermost"))
    assert inner.ceilings[-1] is None and on_mm.tools == ("read", "bash")  # no ceiling there; the inner's answer stands
    with_ceiling = await GatewayEntitlements(lambda _: spec).entitlement("assistant", msg("mattermost"), tools=("read",))
    assert with_ceiling.tools == ("read",)  # a ceiling handed in narrows the gateway's answer too
    # Where other people read — a channel, a thread — ``tools_in_channels`` narrows again, on any gateway;
    # a direct message, and a thread answering one, keeps the gateway's list.
    from crucible.ports.chat.types import KIND_DM, KIND_THREAD

    shared_spec = dataclasses.replace(spec, tools_in_channels=("read", "bash"))
    in_rooms = GatewayEntitlements(lambda _: shared_spec)
    channel = dataclasses.replace(msg("slack"), kind="channel")
    thread = dataclasses.replace(msg("mattermost"), kind=KIND_THREAD)
    direct = dataclasses.replace(msg("slack"), kind=KIND_DM, is_dm=True)
    dm_thread = dataclasses.replace(msg("slack"), kind=KIND_DM, is_dm=True)
    assert (await in_rooms.entitlement("assistant", channel)).tools == ("read",)  # slack's list and the shared one
    assert (await in_rooms.entitlement("assistant", thread)).tools == ("read", "bash")  # no gateway list: the shared one
    assert (await in_rooms.entitlement("assistant", direct)).tools == ("read", "ask_user_buttons")  # the gateway's alone
    assert (await in_rooms.entitlement("assistant", dm_thread)).tools == ("read", "ask_user_buttons")
    # And the profile a Slack conversation runs with is the narrowed one.
    scoped = EntitledProfiles(wiring, narrow_pi_profile).build(
        "assistant", _agent_profile(wiring, spec), await source.entitlement("assistant", msg("slack")), "assistant--slack1",
    ).profile
    assert isinstance(scoped, PiProfile) and scoped.tools == ("read", "ask_user_buttons")
    assert wiring.session_allowlists["assistant--slack1"] == frozenset({"ask_user_buttons"})


async def test_a_message_that_names_no_gateway_gets_the_narrowest_list_of_an_agent_that_narrows() -> None:
    """A door nobody named opens no wider than the narrowest one that is: a
    message with no gateway on an agent with a map is entitled to what every
    named gateway allows — never to the agent's whole list."""
    from pathlib import Path

    from crucible.conversation_profiles import GatewayEntitlements
    from crucible.ports.chat.types import ConversationRef, IncomingMessage

    def msg(gateway: str) -> IncomingMessage:
        return IncomingMessage(
            ref=ConversationRef(channel_id="c", conversation_id="c", message_id="m", thread_root_id=""),
            text="hi", user_id="u1", username="u", gateway=gateway,
        )

    spec = AgentSpec(
        name="assistant", display_name="A", role="r", description="d", profile_dir=Path("."),
        tools=("read", "bash", "send_file"),
        tools_by_gateway=(("slack", ("read", "send_file")), ("http", ("read", "bash"))),
    )
    source = GatewayEntitlements(lambda _: spec)
    assert (await source.entitlement("assistant", msg(""))).tools == ("read",)  # what slack and http both allow
    assert (await source.entitlement("assistant", msg("mattermost"))).tools is None  # a named gateway unnamed in the map: all
    plain = GatewayEntitlements(lambda _: dataclasses.replace(spec, tools_by_gateway=()))
    assert (await plain.entitlement("assistant", msg(""))).tools is None  # no map: nothing to narrow


def test_a_deferred_tool_stays_allowed_is_named_to_the_bridge_and_the_search_tool_and_a_note_are_added(
    tmp_path: Path,
) -> None:
    """A tool the model is not told about until it asks: still in --tools (a
    name left out is not registered, and nothing could load it), named in the
    env the bridge reads, the runtime's search tool added so the model can
    load it, and the prompt naming what can be loaded."""
    from crucible.runtimes.pi.profiles import DEFERRED_NOTE, TOOL_SEARCH
    from crucible.tool_manifests import DEFERRED_ENV

    wiring, spec = _wiring(tmp_path)
    base = _agent_profile(wiring, spec)
    profiles = EntitledProfiles(wiring, narrow_pi_profile)

    scoped = profiles.build(
        "assistant", base,
        Entitlement(tools=("read", "ask_user_buttons", "open_form"), instructions="Be brief.", deferred=("open_form", "not_the_agents")),
        "assistant--dm1",
    ).profile
    assert isinstance(scoped, PiProfile)
    assert scoped.tools == ("read", "ask_user_buttons", "open_form", TOOL_SEARCH)
    assert scoped.env[DEFERRED_ENV] == "open_form"  # the conversation's tools alone, in the agent's order
    assert scoped.append_system_prompt == "Answer in Markdown.\n\nBe brief.\n\n" + DEFERRED_NOTE % "open_form"
    # The server's door is the conversation's whole set: a deferred tool is still the conversation's.
    assert wiring.session_allowlists["assistant--dm1"] == frozenset({"ask_user_buttons", "open_form"})
    # Deferring two names the conversation has: both named, once each, search added once.
    two = profiles.build(
        "assistant", base, Entitlement(deferred=("open_form", "ask_user_buttons", "read")), "assistant--dm1",
    ).profile
    assert isinstance(two, PiProfile)
    assert two.env[DEFERRED_ENV] == "ask_user_buttons,open_form" and two.tools.count(TOOL_SEARCH) == 1  # read is a built-in: declared as it is
    # A built-in alone: nothing to hold back, so nothing is said or added.
    builtin_only = profiles.build("assistant", base, Entitlement(deferred=("read",)), "assistant--dm1").profile
    assert isinstance(builtin_only, PiProfile)
    assert DEFERRED_ENV not in builtin_only.env and TOOL_SEARCH not in builtin_only.tools and "not declared" not in builtin_only.append_system_prompt
    # An agent that names the search tool itself does not get it twice.
    names_it = dataclasses.replace(base, tools=(*base.tools, TOOL_SEARCH))
    again = profiles.build("assistant", names_it, Entitlement(deferred=("open_form",)), "assistant--dm1").profile
    assert isinstance(again, PiProfile) and again.tools.count(TOOL_SEARCH) == 1
    # Nothing deferred: no env, no search tool, no note — the profile as it always was.
    plain = profiles.build("assistant", base, Entitlement(deferred=()), "assistant--dm1").profile
    assert isinstance(plain, PiProfile)
    assert DEFERRED_ENV not in plain.env and TOOL_SEARCH not in plain.tools and "not declared" not in plain.append_system_prompt
    # The two differ in what the process is started with, so a change restarts it.
    from crucible.runtimes.pi.runtime import spawn_fingerprint

    assert spawn_fingerprint(scoped) != spawn_fingerprint(plain) != spawn_fingerprint(two)


async def test_the_gateway_source_passes_the_inners_deferred_names_on() -> None:
    from crucible.conversation_profiles import GatewayEntitlements
    from crucible.ports.chat.types import ConversationRef, IncomingMessage

    spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=Path("/x"), tools=("read", "bash"))

    class Inner:
        async def entitlement(self, agent, msg, *, tools=None):
            return Entitlement(deferred=("bash",))

    msg = IncomingMessage(ref=ConversationRef("c", "c", "m"), text="hi", user_id="u1", username="u", kind="dm", gateway="slack")
    joined = await GatewayEntitlements(lambda _: spec, inner=Inner()).entitlement("assistant", msg)
    assert joined.deferred == ("bash",)


async def test_the_gateway_source_passes_the_inners_agents_on() -> None:
    """The documented wiring puts the application's source inside the
    gateway's: the agents it names must survive the join, or the control is
    nothing — `()` included, which is "ask nobody"."""
    from crucible.conversation_profiles import GatewayEntitlements
    from crucible.ports.chat.types import ConversationRef, IncomingMessage

    spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=Path("/x"), tools=("read",))

    class Inner:
        def __init__(self, agents) -> None:
            self.agents = agents

        async def entitlement(self, agent, msg, *, tools=None):
            return Entitlement(agents=self.agents)

    msg = IncomingMessage(ref=ConversationRef("c", "c", "m"), text="hi", user_id="u1", username="u", kind="dm", gateway="slack")
    assert (await GatewayEntitlements(lambda _: spec, inner=Inner(("jira",))).entitlement("assistant", msg)).agents == ("jira",)
    assert (await GatewayEntitlements(lambda _: spec, inner=Inner(())).entitlement("assistant", msg)).agents == ()
    assert (await GatewayEntitlements(lambda _: spec, inner=Inner(None)).entitlement("assistant", msg)).agents is None


async def test_an_mcp_client_that_may_only_read_gets_the_agent_without_the_tools_that_ask(tmp_path: Path) -> None:
    """The read door, ``McpScopeEntitlements``: a turn on an MCP token without
    ``act`` is entitled to what it would have been without the tools that
    would ask the person for a yes (``requires_confirmation``); a token with
    ``act`` keeps them all, and so does any turn without a token. The door
    takes from what is given: an inner source is asked with the ceiling as it
    came, so a source granting a whole set keeps the set minus its asking
    tools. A specialist's turn an MCP turn asked for inherits the scopes and
    the door."""
    from crucible.conversation_profiles import GatewayEntitlements, McpScopeEntitlements
    from crucible.ports.chat.gateway import (
        GATEWAY_TRUSTED_DELEGATION,
        MCP_CLIENT_ATTRIBUTE,
        MCP_SCOPES_ATTRIBUTE,
    )
    from crucible.ports.chat.types import ConversationRef, IncomingMessage
    from crucible.ports.turn import TurnScope

    wiring, spec = _wiring(tmp_path)
    spec = dataclasses.replace(spec, tools=("read", "bash", "ask_user_buttons", "delegate"))
    assert wiring.registry is not None and wiring.registry.get("delegate").requires_confirmation  # type: ignore[union-attr]

    def msg(gateway: str, scopes: str | None) -> IncomingMessage:
        attributes = {MCP_CLIENT_ATTRIBUTE: "ide", MCP_SCOPES_ATTRIBUTE: scopes} if scopes is not None else {}
        return IncomingMessage(
            ref=ConversationRef(channel_id="c", conversation_id="c", message_id="m", thread_root_id=""),
            text="hi", user_id="okta:7", username="alice", gateway=gateway, kind="dm", is_dm=True,
            turn=TurnScope(turn_id="t", attributes=attributes),
        )

    door = McpScopeEntitlements(lambda name: spec if name == "assistant" else None, wiring.registry)
    assert (await door.entitlement("assistant", msg("mcp", "read"))).tools == ("read", "bash", "ask_user_buttons")
    assert (await door.entitlement("assistant", msg("mcp", "act read"))).tools is None  # the agent's own
    assert (await door.entitlement("assistant", msg("slack", None))).tools is None  # no token: not the door's
    assert (await door.entitlement("other", msg("mcp", "read"))).tools is None  # not an agent of ours
    assert (await door.entitlement("assistant", msg("mcp", "read"), tools=("bash", "delegate"))).tools == ("bash",)
    # The specialist's turn, asked by the MCP turn: the scopes came with the task.
    assert (await door.entitlement("assistant", msg(GATEWAY_TRUSTED_DELEGATION, "read"))).tools == ("read", "bash", "ask_user_buttons")

    class WholeSets:
        """An application that grants a set only when every tool of it is under the ceiling."""

        def __init__(self) -> None:
            self.ceilings: list = []

        async def entitlement(self, agent, msg, *, tools=None):
            self.ceilings.append(tools)
            jira = ("bash", "delegate")
            granted = jira if tools is None or all(t in tools for t in jira) else ()
            return Entitlement(tools=("read", *granted), instructions="Jira is yours.")

    inner = WholeSets()
    door = McpScopeEntitlements(lambda _: spec, wiring.registry, inner=inner)
    narrowed = await door.entitlement("assistant", msg("mcp", "read"))
    assert inner.ceilings == [None]  # the inner saw the ceiling as it came, not the door's cut of it
    assert narrowed == Entitlement(tools=("read", "bash"), instructions="Jira is yours.")  # the set, minus what asks
    # Behind the gateway source: its list is the ceiling the inner sees.
    narrow_spec = dataclasses.replace(spec, tools_by_gateway=(("mcp", ("bash", "delegate")),))
    source = GatewayEntitlements(lambda _: narrow_spec, inner=McpScopeEntitlements(lambda _: narrow_spec, wiring.registry, inner=inner))
    assert (await source.entitlement("assistant", msg("mcp", "read"))).tools == ("bash",)
    assert inner.ceilings[-1] == ("bash", "delegate")
    assert (await source.entitlement("assistant", msg("mcp", "act"))).tools == ("bash", "delegate")


def _with_models(spec: AgentSpec) -> AgentSpec:
    return dataclasses.replace(
        spec, provider="openai", model="gpt-5", fallback_models=("other/backup",),
        models=(ModelOption("openai/gpt-5-mini"), ModelOption("openai/gpt-5", connection_credential("openai"))),
        tools_by_credential=(("connection", ("read", "ask_user_buttons")),),
    )


def test_a_conversation_runs_on_the_model_it_is_entitled_to_when_the_profile_allows_it(tmp_path: Path) -> None:
    wiring, spec = _wiring(tmp_path)
    spec = _with_models(spec)
    base = _agent_profile(wiring, spec)
    profiles = EntitledProfiles(wiring, narrow_pi_profile, spec_of=lambda name: spec)

    # The agent's own model, named: the platform's credential, the profile's fallbacks, every tool.
    own = profiles.build("assistant", base, Entitlement(model="openai/gpt-5"), "assistant--dm1")
    assert (own.model, own.credential) == ("openai/gpt-5", "platform")
    assert isinstance(own.profile, PiProfile)
    assert (own.profile.provider, own.profile.model, own.profile.fallback_models) == ("openai", "gpt-5", ("other/backup",))
    assert own.profile.tools == spec.tools

    # A listed model: the process is started with it.
    other = profiles.build("assistant", base, Entitlement(model="openai/gpt-5-mini"), "assistant--dm1")
    assert isinstance(other.profile, PiProfile)
    assert (other.profile.provider, other.profile.model) == ("openai", "gpt-5-mini")


def test_a_model_on_the_persons_account_takes_that_credentials_tools_and_no_fallback(tmp_path: Path) -> None:
    wiring, spec = _wiring(tmp_path, model_proxy_enabled=True)
    spec = _with_models(spec)
    base = _agent_profile(wiring, spec)
    profiles = EntitledProfiles(wiring, narrow_pi_profile, spec_of=lambda name: spec)

    # The agent's own model comes first: a ref that is the agent's own runs on
    # the platform's credential whatever else lists the same ref.
    assert profiles.build("assistant", base, Entitlement(model="openai/gpt-5"), "assistant--dm1").credential == "platform"

    spec = dataclasses.replace(spec, provider=None, model=None)  # the agent's own left to the deployment
    profiles = EntitledProfiles(wiring, narrow_pi_profile, spec_of=lambda name: spec)
    built = profiles.build(
        "assistant", base, Entitlement(tools=("read", "bash", "ask_user_buttons"), model="openai/gpt-5"), "assistant--dm1",
    )
    assert (built.model, built.credential) == ("openai/gpt-5", "connection:openai")
    assert isinstance(built.profile, PiProfile)
    # The process runs on it under the proxied provider's name: a login the
    # deployment holds for the provider itself cannot stand in for the person's.
    assert (built.profile.provider, built.profile.model) == ("openai-via-engine", "gpt-5")
    # The tools: what the entitlement allows AND what the profile allows a conversation on a person's account.
    assert built.profile.tools == ("read", "ask_user_buttons")
    assert wiring.session_allowlists["assistant--dm1"] == frozenset({"ask_user_buttons"})
    # No fallback by itself: the profile's fallbacks would run on the platform's key.
    assert built.profile.fallback_models == ()
    # The process calls the model through the engine's proxy, on this person's account.
    assert json.loads(built.profile.env[MODEL_PROXY_ENV]) == {"url": "http://127.0.0.1:8422/models/openai", "provider": "openai"}
    # ...unless the entitlement names some.
    named = profiles.build(
        "assistant", base, Entitlement(model="openai/gpt-5", fallback_models=("other/backup",)), "assistant--dm1",
    )
    assert isinstance(named.profile, PiProfile) and named.profile.fallback_models == ("other/backup",)


def test_a_model_the_profile_does_not_list_is_refused(tmp_path: Path) -> None:
    wiring, spec = _wiring(tmp_path)
    spec = _with_models(spec)
    base = _agent_profile(wiring, spec)

    with pytest.raises(ModelNotAllowed, match="may not run model 'anthropic/claude'"):
        EntitledProfiles(wiring, narrow_pi_profile, spec_of=lambda name: spec).build(
            "assistant", base, Entitlement(model="anthropic/claude"), "assistant--dm1",
        )
    # Without the profile to check against, any model named is refused.
    with pytest.raises(ModelNotAllowed):
        EntitledProfiles(wiring, narrow_pi_profile).build("assistant", base, Entitlement(model="openai/gpt-5"), "assistant--dm1")


def test_without_the_model_proxy_a_model_on_the_persons_account_does_not_run(tmp_path: Path) -> None:
    wiring, spec = _wiring(tmp_path)  # the proxy is off
    spec = dataclasses.replace(_with_models(spec), provider=None, model=None)
    base = _agent_profile(wiring, spec)

    with pytest.raises(ModelNotAllowed, match="model proxy is off"):
        EntitledProfiles(wiring, narrow_pi_profile, spec_of=lambda name: spec).build(
            "assistant", base, Entitlement(model="openai/gpt-5"), "assistant--dm1",
        )
    # The platform's own model needs no proxy.
    own = EntitledProfiles(wiring, narrow_pi_profile, spec_of=lambda name: spec).build(
        "assistant", base, Entitlement(model="openai/gpt-5-mini"), "assistant--dm1",
    )
    assert isinstance(own.profile, PiProfile) and MODEL_PROXY_ENV not in own.profile.env


def test_the_deferred_note_says_to_load_a_tool_by_its_exact_name_before_calling_it() -> None:
    """A call to a deferred tool made before tool_search loaded it is answered
    "not found" by the runtime; the note says the order."""
    from crucible.runtimes.pi.profiles import DEFERRED_NOTE

    note = DEFERRED_NOTE % "open_form, mcp__docs__search"
    assert note.startswith("Some tools are not declared until you load them: open_form, mcp__docs__search.")
    assert "Before calling one of them, load it: call tool_search with its exact name" in note


def test_a_server_the_profile_names_by_pattern_keeps_the_tools_the_conversation_was_given() -> None:
    """``mcp__<server>__*`` against a conversation given some of the server's
    tools by name: pi gets those names — before, it got none of them."""
    from pathlib import Path

    from crucible.runtimes.pi import PiProfile

    profile = PiProfile(name="a", config_dir=Path("/agents/a"), timeout=5.0, tools=("read", "mcp__omni__*", "mcp__apps__*"))
    given = ("read", "mcp__omni__trino_query", "mcp__omni__trino_tables", "mcp__other__x")
    narrowed = narrow_pi_profile(profile, tools=given, instructions="", env=None)
    assert narrowed.tools == ("read", "mcp__omni__trino_query", "mcp__omni__trino_tables")
    whole = narrow_pi_profile(profile, tools=("mcp__omni__*",), instructions="", env=None)
    assert whole.tools == ("mcp__omni__*",)
    deferred = narrow_pi_profile(profile, tools=given, instructions="", env=None, deferred=("mcp__omni__trino_tables",))
    assert "tool_search" in deferred.tools and "mcp__omni__trino_tables" in deferred.tools
