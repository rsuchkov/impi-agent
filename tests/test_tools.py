import json
from pathlib import Path

import aiohttp
import pytest

from crucible.builtin_tools import (
    SendEphemeral,
    SendFile,
)
from crucible.ports.chat.admin import ChannelMember
from crucible.ports.chat.directory import StaticDirectory
from crucible.ports.chat.types import PostSnippet
from crucible.testing.directory import SAMPLE_AGENTS
from crucible.tools.base import (
    CAP_FILES,
    SPEAKS_TO_USER_NOTE,
    UNTRUSTED_NOTE,
    Tool,
    ToolContext,
    ToolError,
)
from crucible.tools.registry import build_registry
from crucible.tools.runner import ToolRunner
from crucible.tools.server import ToolServer
from impi.agent_tools import CreateAgent
from impi.chat_tools import (
    CreateChannel,
    CreateChannelSettings,
    InviteToChannel,
    ListAgents,
    ReadChannel,
    SendMessage,
)
from impi.engine_tools import engine_tool_registry
from impi.provisioning import BotCredentials, CreateAgentSettings


class FakeAdmin:
    def __init__(self) -> None:
        self.created: list[tuple] = []
        self.invited: list[tuple] = []
        self.posted: list[tuple] = []  # (channel_id, message, hop_depth)
        self.ephemeral: list[tuple] = []  # (channel_id, user_id, message)
        self.channel_posts: list[PostSnippet] = []

    async def create_channel(self, name, display_name, *, private=True, purpose=""):
        self.created.append((name, display_name, private, purpose))
        return "chan-123"

    async def invite_to_channel(self, channel_id, user_id):
        self.invited.append((channel_id, user_id))

    async def get_channel_members(self, channel_id):
        return [ChannelMember(user_id="u1", username="roman")]

    async def resolve_username(self, username):
        return "uid-" + username.lstrip("@")

    async def open_direct(self, user_id):
        return f"dm-{user_id}"

    async def post_message(self, channel_id, message, *, hop_depth=0):
        self.posted.append((channel_id, message, hop_depth))
        return "post-1"

    async def get_channel_posts(self, channel_id, limit=20):
        return self.channel_posts[:limit]

    async def post_ephemeral(self, channel_id, user_id, message):
        self.ephemeral.append((channel_id, user_id, message))


def _ctx(admin: FakeAdmin) -> ToolContext:
    return ToolContext(agent_name="assistant", directory=StaticDirectory(SAMPLE_AGENTS), chat_admin=admin)


async def test_list_agents_returns_registry() -> None:
    result = await ListAgents().execute(_ctx(FakeAdmin()), {})
    names = [a["name"] for a in result["agents"]]
    assert names == ["assistant", "developer"]
    assert result["agents"][0]["username"] == "assistant-bot"


async def test_create_channel_uses_calling_admin() -> None:
    admin = FakeAdmin()
    result = await CreateChannel().execute(
        _ctx(admin), {"display_name": "Проект X", "private": True}
    )
    assert result["channel_id"] == "chan-123"
    assert admin.created[0][1] == "Проект X"


async def test_create_channel_requires_display_name() -> None:
    try:
        await CreateChannel().execute(_ctx(FakeAdmin()), {})
        raise AssertionError("expected ToolError")
    except ToolError:
        pass


async def test_invite_resolves_agent_name_to_user_id() -> None:
    admin = FakeAdmin()
    await InviteToChannel().execute(
        _ctx(admin), {"channel_id": "chan-123", "target": "developer"}
    )
    assert admin.invited == [("chan-123", "uid-d")]  # resolved via registry


async def test_invite_falls_back_to_username_lookup() -> None:
    admin = FakeAdmin()
    await InviteToChannel().execute(
        _ctx(admin), {"channel_id": "chan-123", "target": "someone-else"}
    )
    assert admin.invited == [("chan-123", "uid-someone-else")]  # via resolve_username


async def test_send_message_posts_with_seed_hop() -> None:
    admin = FakeAdmin()
    result = await SendMessage().execute(
        _ctx(admin), {"channel_id": "chan-1", "message": "@r42-developer привет"}
    )
    assert result == {"posted": True, "post_id": "post-1"}
    # Seeds the cascade one hop in so an agent it @-mentions stays loop-bounded.
    assert admin.posted == [("chan-1", "@r42-developer привет", 1)]


async def test_send_message_requires_channel_and_text() -> None:
    for bad in ({"channel_id": "c"}, {"message": "hi"}):
        try:
            await SendMessage().execute(_ctx(FakeAdmin()), bad)
            raise AssertionError("expected ToolError")
        except ToolError:
            pass


async def test_send_message_wraps_post_failure_as_tool_error() -> None:
    class Boom(FakeAdmin):
        async def post_message(self, channel_id, message, *, hop_depth=0):
            raise RuntimeError("403 not a member")

    try:
        await SendMessage().execute(_ctx(Boom()), {"channel_id": "c", "message": "hi"})
        raise AssertionError("expected ToolError")
    except ToolError as exc:
        assert "member" in str(exc)


async def test_read_channel_returns_author_and_text() -> None:
    admin = FakeAdmin()
    admin.channel_posts = [
        PostSnippet(message_id="p1", username="roman", text="a question"),
        PostSnippet(message_id="p2", username="r42-developer", text="the answer"),
    ]
    result = await ReadChannel().execute(_ctx(admin), {"channel_id": "chan-1"})
    assert result["messages"] == [
        {"author": "roman", "text": "a question"},
        {"author": "r42-developer", "text": "the answer"},
    ]


async def test_read_channel_clamps_bad_limit_to_default() -> None:
    admin = FakeAdmin()
    admin.channel_posts = [PostSnippet(message_id=f"p{i}", username="u", text=str(i)) for i in range(30)]
    # limit 0 is out of range -> falls back to 20.
    result = await ReadChannel().execute(_ctx(admin), {"channel_id": "c", "limit": 0})
    assert len(result["messages"]) == 20


# --- HTTP server (auth + dispatch) -----------------------------------------

async def _server() -> tuple[ToolServer, FakeAdmin]:
    admin = FakeAdmin()
    reg = engine_tool_registry()
    server = ToolServer(
        ToolRunner(
            reg,
            directory=StaticDirectory(SAMPLE_AGENTS),
            admins={"assistant": admin},
            allowlists={"assistant": frozenset(reg.names())},  # assistant may call all
        ),
        tokens={"secret-tok": "assistant"},
        port=0,
    )
    await server.start()
    return server, admin


async def test_server_runs_tool_with_valid_token() -> None:
    server, admin = await _server()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/create_channel",
                json={"display_name": "War Room"},
                headers={"X-Tool-Token": "secret-tok"},
            ) as resp:
                assert resp.status == 200
                body = await resp.json()
                assert body["result"]["channel_id"] == "chan-123"
        assert admin.created[0][1] == "War Room"
    finally:
        await server.stop()


async def test_server_rejects_bad_token() -> None:
    server, _ = await _server()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/list_agents",
                json={},
                headers={"X-Tool-Token": "wrong"},
            ) as resp:
                assert resp.status == 401
    finally:
        await server.stop()


async def test_server_unknown_tool_is_404() -> None:
    server, _ = await _server()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/nope",
                json={},
                headers={"X-Tool-Token": "secret-tok"},
            ) as resp:
                assert resp.status == 404
    finally:
        await server.stop()


async def test_server_forbids_tool_outside_agent_allowlist() -> None:
    # A valid token only authorizes the agent's OWN tools — an existing tool the
    # agent doesn't allowlist is 403, not run (server-side enforcement).
    admin = FakeAdmin()
    server = ToolServer(
        ToolRunner(
            engine_tool_registry(),
            directory=StaticDirectory(SAMPLE_AGENTS),
            admins={"assistant": admin},
            allowlists={"assistant": frozenset({"list_agents"})},  # NOT create_channel
        ),
        tokens={"tok": "assistant"},
        port=0,
    )
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/list_agents", json={},
                headers={"X-Tool-Token": "tok"},
            ) as resp:
                assert resp.status == 200  # allowlisted -> runs
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/create_channel", json={"display_name": "X"},
                headers={"X-Tool-Token": "tok"},
            ) as resp:
                assert resp.status == 403  # exists but not allowlisted -> refused
        assert admin.created == []  # never reached execute
    finally:
        await server.stop()


async def test_server_tool_error_is_400() -> None:
    server, _ = await _server()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/create_channel",
                json={},  # missing display_name -> ToolError
                headers={"X-Tool-Token": "secret-tok"},
            ) as resp:
                assert resp.status == 400
                assert "display_name" in (await resp.json())["error"]
    finally:
        await server.stop()


def _ctx_owner(admin: FakeAdmin) -> ToolContext:
    return ToolContext(
        agent_name="assistant",
        directory=StaticDirectory(SAMPLE_AGENTS),
        chat_admin=admin,
        settings=CreateChannelSettings(auto_invite_owner=True, owner_username="r42x"),
    )


async def test_create_private_channel_auto_invites_owner() -> None:
    admin = FakeAdmin()
    result = await CreateChannel().execute(_ctx_owner(admin), {"display_name": "Секрет", "private": True})
    assert result["owner_invited"] is True
    assert admin.invited == [("chan-123", "uid-r42x")]  # owner resolved + added


async def test_public_channel_does_not_auto_invite_owner() -> None:
    admin = FakeAdmin()
    result = await CreateChannel().execute(_ctx_owner(admin), {"display_name": "Открытый", "private": False})
    assert "owner_invited" not in result
    assert admin.invited == []


async def test_auto_invite_skipped_when_owner_unset() -> None:
    admin = FakeAdmin()
    ctx = ToolContext(
        agent_name="assistant", directory=StaticDirectory(SAMPLE_AGENTS), chat_admin=admin,
        settings=CreateChannelSettings(auto_invite_owner=True, owner_username=""),  # no owner
    )
    result = await CreateChannel().execute(ctx, {"display_name": "X", "private": True})
    assert "owner_invited" not in result
    assert admin.invited == []


# --- registry manifest (single source of truth) ----------------------------

def test_registry_manifest_carries_schema() -> None:
    reg = engine_tool_registry()
    manifest = reg.manifest(("list_agents", "create_channel", "unknown"))
    names = [e["name"] for e in manifest]
    assert names == ["list_agents", "create_channel"]  # unknown skipped
    cc = next(e for e in manifest if e["name"] == "create_channel")
    assert cc["parameters"]["required"] == ["display_name"]
    assert cc["description"]


def test_registry_knows_all_default_tools() -> None:
    reg = engine_tool_registry()
    assert set(reg.names()) == {
        "list_agents", "create_channel", "invite_to_channel", "get_channel_members",
        "send_message", "read_channel", "create_agent",
        "ask_user_buttons", "ask_user_select", "open_form", "send_ephemeral",
        "send_file", "open_screen", "delegate", "delegation_status", "cancel_delegation", "ask_agent", "ask_agent_later",
        "await_agents",
        "list_skills", "install_skill", "assign_skill", "remove_skill",
        "schedule_task", "list_tasks", "cancel_task", "pause_task",
        "connected_accounts", "connected_api_read", "connected_api_write", "run_python",
        "read_message",
    }


async def test_server_injects_per_tool_config() -> None:
    admin = FakeAdmin()
    server = ToolServer(
        ToolRunner(
            engine_tool_registry(),
            directory=StaticDirectory(SAMPLE_AGENTS),
            admins={"assistant": admin},
            allowlists={"assistant": frozenset({"create_channel"})},
            tool_configs={"create_channel": CreateChannelSettings(auto_invite_owner=True, owner_username="r42x")},
        ),
        tokens={"tok": "assistant"},
        port=0,
    )
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/create_channel",
                json={"display_name": "Секрет", "private": True},
                headers={"X-Tool-Token": "tok"},
            ) as resp:
                body = await resp.json()
        assert body["result"]["owner_invited"] is True  # per-tool config reached create_channel
        assert admin.invited == [("chan-123", "uid-r42x")]
    finally:
        await server.stop()


def test_registry_load_configs_is_generic() -> None:
    # create_channel declares settings_cls -> its config is loaded; tools without
    # settings are absent. Adding a configured tool needs no wiring change.
    reg = engine_tool_registry()
    configs = reg.load_configs(env_file="/nonexistent.env")  # isolate from real .env
    assert "create_channel" in configs
    assert isinstance(configs["create_channel"], CreateChannelSettings)
    assert "list_agents" not in configs  # no settings_cls


async def test_tool_runs_without_an_admin_client() -> None:
    # A gateway without channel administration (e.g. Slack) registers no admin;
    # a tool that doesn't need one must still run — not 500 on a missing admin.
    reg = engine_tool_registry()
    server = ToolServer(
        ToolRunner(
            reg,
            directory=StaticDirectory(SAMPLE_AGENTS),
            admins={},  # no admin client for this agent
            allowlists={"assistant": frozenset({"list_agents"})},
        ),
        tokens={"tok": "assistant"},
        port=0,
    )
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/list_agents",
                json={},
                headers={"X-Tool-Token": "tok"},
            ) as resp:
                assert resp.status == 200
                assert "agents" in (await resp.json())["result"]
    finally:
        await server.stop()


# --- create_agent -------------------------------------------------------------

def _create_agent_settings(tmp_path) -> CreateAgentSettings:
    return CreateAgentSettings(
        _env_file=None,  # hermetic: never read the developer's real .env  # pyright: ignore[reportCallIssue]
        admin_token="admin-pat",
        mattermost_url="http://mm:8065",
        agents_path=str(tmp_path / "profiles"),
        dotenv_path=str(tmp_path / ".env"),
        gateway="mattermost",
    )


def _support_ctx(settings) -> ToolContext:
    return ToolContext(
        agent_name="support", directory=StaticDirectory(SAMPLE_AGENTS), settings=settings
    )


async def test_create_agent_is_refused_to_non_support_agents(tmp_path) -> None:
    ctx = ToolContext(
        agent_name="assistant",  # a user agent that somehow allowlisted the tool
        directory=StaticDirectory(SAMPLE_AGENTS),
        settings=_create_agent_settings(tmp_path),
    )
    try:
        await CreateAgent().execute(ctx, {"name": "x", "role": "r"})
        raise AssertionError("expected ToolError")
    except ToolError as exc:
        assert "support" in str(exc)
    assert not (tmp_path / "profiles").exists()  # nothing was written


async def test_create_agent_provisions_and_writes_everything(tmp_path, monkeypatch) -> None:
    import impi.agent_tools as agent_tools

    async def fake_provision(url, admin_token, *, username, **kwargs):
        assert (url, admin_token, username) == ("http://mm:8065", "admin-pat", "tutor")
        return BotCredentials(user_id="uid", username=username, token="minted", team="main")

    monkeypatch.setattr(agent_tools, "provision_mm_bot", fake_provision)
    result = await CreateAgent().execute(
        _support_ctx(_create_agent_settings(tmp_path)),
        {"name": "tutor", "role": "tutor", "system_prompt": "Ты репетитор.\n"},
    )
    assert result["created"] is True and result["restart_required"] is True
    profile = tmp_path / "profiles" / "agents" / "tutor"
    assert (profile / "agent.yaml").exists()
    assert (profile / "SYSTEM.md").read_text() == "Ты репетитор.\n"
    assert "AGENTS_MM_TOKEN__TUTOR=minted" in (tmp_path / ".env").read_text()


async def test_create_agent_writes_gateway_override_on_slack_default(tmp_path, monkeypatch) -> None:
    import impi.agent_tools as agent_tools

    async def fake_provision(url, admin_token, *, username, **kwargs):
        return BotCredentials(user_id="uid", username=username, token="minted")

    monkeypatch.setattr(agent_tools, "provision_mm_bot", fake_provision)
    settings = _create_agent_settings(tmp_path)
    settings.gateway = "slack"  # engine default gateway is not mattermost
    await CreateAgent().execute(_support_ctx(settings), {"name": "mm-one", "role": "r"})
    assert "AGENTS_GATEWAY__MM_ONE=mattermost" in (tmp_path / ".env").read_text()


async def test_create_agent_rolls_back_profile_when_provisioning_fails(tmp_path, monkeypatch) -> None:
    import impi.agent_tools as agent_tools
    from impi.provisioning import ProvisioningError

    async def fail(*args, **kwargs):
        raise ProvisioningError("username taken")

    monkeypatch.setattr(agent_tools, "provision_mm_bot", fail)
    try:
        await CreateAgent().execute(
            _support_ctx(_create_agent_settings(tmp_path)), {"name": "dup", "role": "r"}
        )
        raise AssertionError("expected ToolError")
    except ToolError as exc:
        assert "taken" in str(exc)
    # No orphan profile is left behind for a bot that was never created.
    assert not (tmp_path / "profiles" / "agents" / "dup").exists()


async def test_create_agent_requires_admin_token(tmp_path) -> None:
    settings = _create_agent_settings(tmp_path)
    settings.admin_token = ""
    try:
        await CreateAgent().execute(_support_ctx(settings), {"name": "x", "role": "r"})
        raise AssertionError("expected ToolError")
    except ToolError as exc:
        assert "TOOL_CREATE_AGENT_ADMIN_TOKEN" in str(exc)


def test_create_agent_is_confirmation_gated() -> None:
    # Declared on the class, where the tool server reads it — and advertised
    # only to an agent whose deployment has a gate to ask with.
    from crucible.tools.base import CAP_CONFIRMATION
    from crucible.tools.wiring import _gate_tools

    assert CreateAgent.requires_confirmation is True
    reg = engine_tool_registry()
    kept, dropped = _gate_tools(reg, ("create_agent",), frozenset())
    assert kept == () and dropped == {"create_agent": frozenset({CAP_CONFIRMATION})}
    kept, dropped = _gate_tools(reg, ("create_agent",), frozenset({CAP_CONFIRMATION}))
    assert kept == ("create_agent",) and dropped == {}


# --- tools that speak for themselves ------------------------------------------
#
# The rule these pin: a tool whose posted message IS the agent's reply says so by
# DECLARING it, and the sentence the model reads is generated from that
# declaration. It used to be written by hand in each description, in three
# different phrasings, with the fourth tool never told at all — which is how an
# agent came to post a widget and then repeat itself in a message of its own.

def test_the_built_in_tools_that_only_ask_read_or_show_say_they_are_not_destructive() -> None:
    """The flag an application's auto mode may pass a call on: False only on
    the tools that change nothing — the widgets, the listings, the reads."""
    from crucible.builtin_tools import (
        AskUserButtons,
        AskUserSelect,
        OpenForm,
        OpenScreen,
    )
    from impi.chat_tools import (
        CreateChannel,
        GetChannelMembers,
        ListAgents,
        ReadChannel,
        SendMessage,
    )
    from impi.skill_tools import InstallSkill, ListSkills
    from impi.task_tools import CancelTask, ListTasks, ScheduleTask

    harmless = (AskUserButtons, AskUserSelect, OpenForm, OpenScreen, SendEphemeral, ListAgents, GetChannelMembers, ReadChannel, ListSkills, ListTasks)
    assert all(t.destructive is False for t in harmless)
    changing = (SendFile, CreateChannel, SendMessage, InstallSkill, ScheduleTask, CancelTask)
    assert all(t.destructive is True for t in changing)


def test_the_speech_note_is_generated_not_written_by_hand() -> None:
    # Exactly once in what the model is shown, and nowhere in the tool's own
    # description — the moment someone pastes it in by hand, the wordings can
    # drift apart again, which is the whole thing this replaces.
    reg = engine_tool_registry()
    speaking = ("ask_user_buttons", "ask_user_select", "open_form", "open_screen")
    for entry in reg.manifest(speaking):
        declared = reg.get(entry["name"])
        assert declared is not None
        assert entry["description"].count(SPEAKS_TO_USER_NOTE) == 1
        assert entry["description"].endswith(SPEAKS_TO_USER_NOTE)
        assert SPEAKS_TO_USER_NOTE not in declared.description
    plain = reg.manifest(("send_file", "send_ephemeral", "list_agents"))
    assert all(SPEAKS_TO_USER_NOTE not in e["description"] for e in plain)


def test_no_tool_description_repeats_the_turn_ending_prose() -> None:
    # The anti-drift pin. A description says WHAT the tool does and where the
    # answer arrives; how to speak around it comes from the flag, once.
    reg = engine_tool_registry()
    for name in reg.names():
        declared = reg.get(name)
        assert declared is not None
        described = declared.description.lower()
        assert "fire-and-forget" not in described, name
        assert "turn ends" not in described, name


def test_exactly_the_interaction_tools_speak_to_the_user() -> None:
    # send_file and send_ephemeral are deliberately absent: both post something,
    # but neither is the whole of what the agent has to say, and "do not repeat
    # what was posted" would be wrong advice beside a file.
    reg = engine_tool_registry()
    tools = {name: reg.get(name) for name in reg.names()}
    assert all(t is not None for t in tools.values())
    speaking = {name for name, t in tools.items() if t is not None and t.speaks_to_user}
    assert speaking == {"ask_user_buttons", "ask_user_select", "open_form", "open_screen"}


# --- untrusted results --------------------------------------------------------

def test_exactly_the_tools_that_quote_people_return_untrusted_text() -> None:
    # What a channel holds was written by whoever is in it, and what a
    # provider's API answers by whoever wrote the issue or the page. Listings of
    # the operator's own agents, tasks and skills are not flagged: the operator
    # put them there.
    reg = engine_tool_registry()
    tools = {name: reg.get(name) for name in reg.names()}
    untrusted = {n for n, t in tools.items() if t is not None and t.returns_untrusted}
    assert untrusted == {"read_channel", "get_channel_members", "connected_api_read", "connected_api_write", "read_message"}


def test_the_manifest_tells_the_model_which_results_are_other_peoples_text() -> None:
    reg = engine_tool_registry()
    entries = {e["name"]: e for e in reg.manifest(("read_channel", "list_agents"))}
    assert entries["read_channel"]["returns_untrusted"] is True
    assert entries["read_channel"]["description"].endswith(UNTRUSTED_NOTE)
    assert entries["list_agents"]["returns_untrusted"] is False
    assert UNTRUSTED_NOTE not in entries["list_agents"]["description"]


# --- confirmation previews ----------------------------------------------------

def test_every_confirmed_tool_describes_its_call() -> None:
    # The card is the last line of defence against a call the model was talked
    # into; a confirmed tool that leaves it to the raw arguments has no preview.
    from crucible.tools.base import Describing

    reg = engine_tool_registry()
    tools = [reg.get(name) for name in reg.names()]
    gated = [t for t in tools if t is not None and t.requires_confirmation]
    assert gated, "no confirmed tool is registered — the check is vacuous"
    assert all(isinstance(t, Describing) for t in gated)


async def test_create_agent_describes_the_agent_it_would_create(tmp_path) -> None:
    preview = await CreateAgent().describe(
        _support_ctx(_create_agent_settings(tmp_path)),
        {"name": "scribe", "role": "note-taker", "system_prompt": "You take notes."},
    )
    assert preview is not None
    assert preview.title == "create the agent scribe"
    rows = {row.label: row.value for row in preview.rows}
    assert rows["Agent"] == "scribe" and rows["Role"] == "note-taker"
    assert rows["Gateway"] == "mattermost"
    assert rows["Profile"].endswith("profiles/agents/scribe")
    assert rows["System prompt"] == "You take notes."
    assert "Display name" not in rows  # not given, not shown


# --- a session id has to be proven ---------------------------------------------

async def test_server_refuses_a_token_that_is_not_ascii_without_crashing() -> None:
    """The header is whatever the caller put there; a 500 on a byte would be a
    way to tell tokens apart."""
    server, _ = await _server()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/list_agents",
                json={},
                headers={"X-Tool-Token": "тайна".encode().decode("latin-1")},  # Non-ASCII on purpose
            ) as resp:
                assert resp.status == 401
    finally:
        await server.stop()


async def test_without_a_proof_book_a_call_that_names_no_session_still_runs() -> None:
    """A composition that issues no proofs (a stand with no runtime of its own)
    cannot demand one."""
    server, _ = await _server()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/list_agents", json={},
                headers={"X-Tool-Token": "secret-tok"},
            ) as resp:
                assert resp.status == 200
    finally:
        await server.stop()


def test_connections_are_promised_exactly_when_they_are_handed_over(tmp_path) -> None:
    from crucible.config import ToolSettings
    from crucible.tools.base import CAP_CONNECTIONS
    from crucible.tools.wiring import ToolWiring

    def wiring(**flags) -> ToolWiring:
        return ToolWiring(
            ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900),
            registry=engine_tool_registry(),
            data_dir=str(tmp_path), interactivity_on=False, **flags,
        )

    build = dict(directory=StaticDirectory(SAMPLE_AGENTS), interaction_svc=None, dotenv_path=str(tmp_path / ".env"))
    promised = wiring(connections_on=True)
    assert CAP_CONNECTIONS in promised.base_caps and CAP_CONNECTIONS not in wiring().base_caps
    with pytest.raises(ValueError, match="disagree"):
        promised.build_runner(**build)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="disagree"):
        wiring().build_runner(**build, connections=lambda a, u, g, t: None)  # type: ignore[arg-type]
    assert promised.build_runner(**build, connections=lambda a, u, g, t: None) is not None  # type: ignore[arg-type]


async def test_the_server_refuses_a_tool_outside_the_conversations_set() -> None:
    # The second door: the agent has the tool, this conversation was not given
    # it. Another conversation of the same agent, with no entry, has them all.
    from crucible.tools.runner import NOT_IN_CONVERSATION_ERROR

    admin = FakeAdmin()
    server = ToolServer(
        ToolRunner(
            engine_tool_registry(),
            directory=StaticDirectory(SAMPLE_AGENTS),
            admins={"assistant": admin},
            allowlists={"assistant": frozenset({"list_agents", "create_channel"})},
            session_allowlists={"assistant--narrow": frozenset({"list_agents"})},
        ),
        tokens={"tok": "assistant"},
        port=0,
    )
    await server.start()
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/create_channel", json={"display_name": "X"},
                headers={"X-Tool-Token": "tok", "X-Runtime-Session": "assistant--narrow"},
            ) as resp:
                assert resp.status == 403
                assert (await resp.json()) == {"error": NOT_IN_CONVERSATION_ERROR}
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/list_agents", json={},
                headers={"X-Tool-Token": "tok", "X-Runtime-Session": "assistant--narrow"},
            ) as resp:
                assert resp.status == 200  # in the conversation's set
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/create_channel", json={"display_name": "Y"},
                headers={"X-Tool-Token": "tok", "X-Runtime-Session": "assistant--wide"},
            ) as resp:
                assert resp.status == 200  # no entry: the agent's whole allowlist
        assert [c[1] for c in admin.created] == ["Y"]
    finally:
        await server.stop()


def test_session_env_writes_the_conversations_manifest_within_the_agents(tmp_path: Path) -> None:
    from crucible.config import ToolSettings
    from crucible.ports.agent import AgentSpec
    from crucible.tool_manifests import MANIFEST_ENV
    from crucible.tools import ToolWiring

    wiring = ToolWiring(
        ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900),
        registry=engine_tool_registry(), data_dir=str(tmp_path), interactivity_on=True,
    )
    spec = AgentSpec(
        name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path,
        tools=("list_agents", "ask_user_buttons"),
    )
    wiring.enroll(spec, None)
    agent_env = wiring.profile_env(spec)
    assert agent_env is not None

    env = wiring.session_env("assistant", "assistant--dm1", ("ask_user_buttons", "create_channel", "ask_user_buttons"))

    assert env is not None
    assert env[MANIFEST_ENV] == str((tmp_path / "tool-manifests" / "assistant" / "assistant--dm1.json").resolve())
    assert env["TOOL_TOKEN"] == agent_env["TOOL_TOKEN"]
    assert wiring.session_allowlists["assistant--dm1"] == frozenset({"ask_user_buttons"})  # the agent's is the ceiling
    manifest = json.loads(Path(env[MANIFEST_ENV]).read_text())
    assert [entry["name"] for entry in manifest] == ["ask_user_buttons"]

    # Back to the agent's own: the entry goes, the env names the agent's manifest.
    back = wiring.session_env("assistant", "assistant--dm1", None)
    assert back == agent_env
    assert "assistant--dm1" not in wiring.session_allowlists
    with pytest.raises(ValueError):
        wiring.session_env("assistant", "../escape", ("list_agents",))


def test_a_conversation_is_not_told_of_tools_its_gateway_cannot_carry_out(tmp_path: Path) -> None:
    """A gateway with no cards (``CAP_CONFIRMATION`` denied) beside one with
    them: the agent advertises a widget tool, and a conversation on the first
    is not told of it — the runner would refuse it there anyway."""
    from crucible.config import ToolSettings
    from crucible.ports.agent import AgentSpec
    from crucible.tool_manifests import MANIFEST_ENV
    from crucible.tools import ToolWiring
    from crucible.tools.base import CAP_WIDGETS

    wiring = ToolWiring(
        ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900),
        registry=engine_tool_registry(), data_dir=str(tmp_path), interactivity_on=True,
    )
    spec = AgentSpec(
        name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path,
        tools=("list_agents", "ask_user_buttons"),
    )
    wiring.enroll(spec, None, gateway="slack")
    wiring.enroll(spec, None, gateway="kiosk", denied_caps=frozenset({CAP_WIDGETS}))
    agent_env = wiring.profile_env(spec)
    assert wiring.allowlists["assistant"] == frozenset({"list_agents", "ask_user_buttons"})

    assert wiring.session_env("assistant", "assistant--slack", None, gateway="slack") == agent_env
    env = wiring.session_env("assistant", "assistant--kiosk", None, gateway="kiosk")
    assert env is not None and wiring.session_allowlists["assistant--kiosk"] == frozenset({"list_agents"})
    assert [entry["name"] for entry in json.loads(Path(env[MANIFEST_ENV]).read_text())] == ["list_agents"]
    named = wiring.session_env("assistant", "assistant--kiosk", ("ask_user_buttons",), gateway="kiosk")
    assert named is not None and wiring.session_allowlists["assistant--kiosk"] == frozenset()


async def test_the_servers_session_door_is_the_mapping_it_was_built_with_even_when_empty() -> None:
    # The wiring's mapping is empty when the server is built and filled as
    # conversations start; a server that copied it would never see an entry.
    from crucible.tools.runner import NOT_IN_CONVERSATION_ERROR

    door: dict[str, frozenset[str]] = {}
    server = ToolServer(
        ToolRunner(
            engine_tool_registry(),
            directory=StaticDirectory(SAMPLE_AGENTS),
            admins={"assistant": FakeAdmin()},
            allowlists={"assistant": frozenset({"list_agents", "create_channel"})},
            session_allowlists=door,
        ),
        tokens={"tok": "assistant"},
        port=0,
    )
    await server.start()
    try:
        door["assistant--narrow"] = frozenset({"list_agents"})  # written after the build
        async with aiohttp.ClientSession() as s:
            async with s.post(
                f"http://127.0.0.1:{server.port}/tool/create_channel", json={"display_name": "X"},
                headers={"X-Tool-Token": "tok", "X-Runtime-Session": "assistant--narrow"},
            ) as resp:
                assert resp.status == 403
                assert (await resp.json()) == {"error": NOT_IN_CONVERSATION_ERROR}
    finally:
        await server.stop()


def test_two_tools_with_one_name_are_refused_when_the_registry_is_built() -> None:
    # Said at startup, not resolved by whichever came later in the list.
    from impi.chat_tools import ListAgents

    with pytest.raises(ValueError, match="two tools are called 'list_agents'"):
        build_registry([ListAgents, ListAgents()])  # a class and a configured instance alike


def test_a_registry_takes_classes_and_instances_alike() -> None:
    from impi.chat_tools import ListAgents, ReadChannel

    reg = build_registry([ListAgents, ReadChannel()])
    assert reg.names() == ["list_agents", "read_channel"]


def test_a_module_contributes_what_it_marks_and_nothing_it_imports() -> None:
    # The mark is the root's permission to list a class; a base that is also a
    # Tool subclass, and a tool re-exported from another module, are not it.
    import types
    from typing import Any, ClassVar

    from crucible.tools.registry import tool
    from impi.chat_tools import ListAgents

    module = types.ModuleType("app.tools")

    class _Base(Tool):  # a helper: no mark, so never offered
        name = "base"
        description = ""
        parameters: ClassVar[dict[str, Any]] = {}

        async def run(self, args: dict[str, Any], ctx: ToolContext) -> Any:
            return None

    @tool
    class Offered(_Base):
        name = "offered"

    class Unmarked(_Base):  # the mark is not inherited
        name = "unmarked"

    for cls in (_Base, Offered, Unmarked):
        cls.__module__ = module.__name__
    vars(module).update(Base=_Base, Offered=Offered, Unmarked=Unmarked, ListAgents=ListAgents)

    assert build_registry(module).names() == ["offered"]
    # ...so two modules sharing an import do not make a duplicate; a tool
    # marked in each of two sources still does.
    from impi import chat_tools

    assert "offered" in build_registry(module, chat_tools).names()
    with pytest.raises(ValueError, match="two tools are called 'offered'"):
        build_registry(module, [Offered])


def test_a_captioning_tool_captions_its_calls_and_a_failing_or_plain_one_gives_nothing() -> None:
    from collections.abc import Mapping
    from typing import Any, ClassVar

    from crucible.ports.agent.captions import ChainedCaptions
    from crucible.runtimes.pi.captions import PiBuiltinCaptions
    from crucible.tools.base import Tool, ToolContext
    from impi.chat_tools import ListAgents, ReadChannel

    class Issue(Tool):
        name: ClassVar[str] = "read_issue"
        description: ClassVar[str] = ""
        parameters: ClassVar[dict[str, Any]] = {}

        async def run(self, args: dict[str, Any], ctx: ToolContext) -> Any:
            return None

        def caption(self, args: Mapping[str, Any]) -> str | None:
            return f"Reading {args['key']}"  # KeyError without a key: a failure, not a crash

    class Named(Tool):
        name: ClassVar[str] = "add_comment"
        description: ClassVar[str] = ""
        display_name: ClassVar[str] = "Add a comment"
        parameters: ClassVar[dict[str, Any]] = {}

        async def run(self, args: dict[str, Any], ctx: ToolContext) -> Any:
            return None

    reg = build_registry([Issue, ListAgents, ReadChannel, Named])
    assert reg.caption("read_issue", {"key": "X-1"}) == "Reading X-1"
    assert reg.caption("read_issue", {}) == ""  # the caption failed: nothing, and the turn goes on
    assert reg.caption("list_agents", {}) == ""  # not Captioning, no display name: the id stays
    assert reg.caption("add_comment", {}) == "Add a comment"  # the name it shows a person on a card
    assert reg.caption("no_such_tool", {}) == ""
    assert reg.caption("read_channel", {"channel_id": "town-square"}) == "Reading channel town-square"

    chained = ChainedCaptions(reg, PiBuiltinCaptions())
    assert chained.caption("read_issue", {"key": "X-2"}) == "Reading X-2"
    assert chained.caption("read", {"path": "/srv/agents/assistant/SYSTEM.md"}) == "Reading SYSTEM.md"
    assert chained.caption("grep", {"pattern": "TODO"}) == "Searching for TODO"
    assert chained.caption("bash", {"command": "rm -rf /"}) == ""  # the command is the argument: never shown


def test_delegation_is_promised_exactly_when_the_server_can_post_it(tmp_path) -> None:
    from crucible.config import ToolSettings
    from crucible.tools.base import CAP_DELEGATION
    from crucible.tools.wiring import ToolWiring

    def wiring(**flags) -> ToolWiring:
        return ToolWiring(
            ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900),
            registry=engine_tool_registry(),
            data_dir=str(tmp_path), interactivity_on=False, **flags,
        )

    class _Delegation:
        async def delegate(self, agent, runtime_session_id, to, task, paths=()):
            return None

    build = dict(directory=StaticDirectory(SAMPLE_AGENTS), interaction_svc=None, dotenv_path=str(tmp_path / ".env"))
    promised = wiring(delegation_on=True)
    assert CAP_DELEGATION in promised.base_caps and CAP_DELEGATION not in wiring().base_caps
    with pytest.raises(ValueError, match="disagree"):
        promised.build_runner(**build)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="disagree"):
        wiring().build_runner(**build, delegation_svc=_Delegation())  # type: ignore[arg-type]
    assert promised.build_runner(**build, delegation_svc=_Delegation()) is not None  # type: ignore[arg-type]


def test_the_manifests_are_written_again_once_the_tools_settings_are_read(tmp_path) -> None:
    """A tool's description may follow its settings: what an agent's process
    reads is written from them, though its manifest was first written before."""
    from crucible.config import ToolSettings
    from crucible.ports.agent import AgentSpec
    from crucible.tools.wiring import ToolWiring

    wiring = ToolWiring(
        ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900),
        registry=engine_tool_registry(), data_dir=str(tmp_path), interactivity_on=False,
    )
    spec = AgentSpec(name="assistant", display_name="a", role="r", description="", profile_dir=tmp_path, tools=("run_python",))
    wiring.enroll(spec, None, gateway="slack")
    env = wiring.profile_env(spec)
    assert env is not None
    manifest = Path(env["TOOL_MANIFEST"])

    def described() -> str:
        (entry,) = json.loads(manifest.read_text(encoding="utf-8"))
        return entry["description"]

    assert "types are checked before it runs" not in described()
    dotenv = tmp_path / ".env"
    dotenv.write_text("TOOL_RUN_PYTHON_TYPE_CHECK=true\n", encoding="utf-8")
    assert wiring.build_runner(directory=StaticDirectory(SAMPLE_AGENTS), interaction_svc=None, dotenv_path=str(dotenv)) is not None  # type: ignore[arg-type]
    assert "types are checked before it runs" in described()


def test_every_enrolled_agent_has_the_engines_own_door_with_a_tasks_turns_capabilities(tmp_path) -> None:
    from crucible.config import ToolSettings
    from crucible.ports.agent import AgentSpec
    from crucible.ports.chat.gateway import (
        GATEWAY_DELEGATION,
        GATEWAY_TRUSTED_DELEGATION,
    )
    from crucible.tools.base import (
        CAP_CONFIRMATION,
        CAP_DELEGATION,
        CAP_WIDGETS,
    )
    from crucible.tools.wiring import DELEGATED_TURN_DENIED, ToolWiring

    wiring = ToolWiring(
        ToolSettings(enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900),
        registry=engine_tool_registry(), data_dir=str(tmp_path),
        interactivity_on=True, files_on=True, confirmations_on=True, delegation_on=True,
    )
    spec = AgentSpec(name="assistant", display_name="a", role="r", description="", profile_dir=tmp_path, tools=("delegate", "send_file"))
    wiring.enroll(spec, None, extra_caps=frozenset(), gateway="slack")
    by_gateway = wiring.gateway_caps["assistant"]
    assert {CAP_WIDGETS, CAP_FILES, CAP_CONFIRMATION, CAP_DELEGATION} <= by_gateway["slack"]
    # The task's turn: none of what needs a person or a conversation of somebody's.
    assert by_gateway[GATEWAY_DELEGATION] == frozenset()  # every capability the deployment has needs a person or a place
    assert DELEGATED_TURN_DENIED >= wiring.base_caps
    assert wiring.gateway_admins["assistant"][GATEWAY_DELEGATION] is None
    # The agent's own allowlist is what any of its gateways can serve: the door takes nothing away.
    assert wiring.allowlists["assistant"] == {"delegate", "send_file"}
    # A headless agent enrols through the door alone, with the same capabilities.
    coder = AgentSpec(name="coder", display_name="c", role="r", description="", profile_dir=tmp_path, tools=("delegate",), headless=True)
    wiring.enroll(coder, None, gateway=GATEWAY_DELEGATION)  # the door's denials are the door's own
    # Beside it, the trusted door: a person is there to confirm (the card goes
    # to the asker's conversation); their accounts too, where the deployment connects any.
    assert wiring.gateway_caps["coder"] == {GATEWAY_DELEGATION: frozenset(), GATEWAY_TRUSTED_DELEGATION: frozenset({CAP_CONFIRMATION})}
    assert wiring.allowlists["coder"] == frozenset()  # delegate needs a person to confirm it; there is none


async def test_create_agent_names_the_runtime_in_the_profile_and_refuses_an_unknown_one(tmp_path, monkeypatch) -> None:
    import yaml

    import impi.agent_tools as agent_tools

    async def fake_provision(url, admin_token, *, username, **kwargs):
        return BotCredentials(user_id="uid", username=username, token="minted")

    monkeypatch.setattr(agent_tools, "provision_mm_bot", fake_provision)
    ctx = _support_ctx(_create_agent_settings(tmp_path))
    preview = await CreateAgent().describe(ctx, {"name": "coder", "role": "r", "runtime": "claude"})
    assert preview is not None and ("Runtime", "claude") in [(row.label, row.value) for row in preview.rows]
    await CreateAgent().execute(ctx, {"name": "coder", "role": "r", "runtime": "claude"})
    data = yaml.safe_load((tmp_path / "profiles" / "agents" / "coder" / "agent.yaml").read_text())
    assert data["runtime"]["kind"] == "claude"
    with pytest.raises(ToolError, match="runtime 'hermes' is not one of pi, claude, codex"):
        await CreateAgent().execute(ctx, {"name": "other", "role": "r", "runtime": "hermes"})
    assert not (tmp_path / "profiles" / "agents" / "other").exists()
    # One on codex is scaffolded to what codex runs.
    await CreateAgent().execute(ctx, {"name": "scribe", "role": "r", "runtime": "codex"})
    scribe = yaml.safe_load((tmp_path / "profiles" / "agents" / "scribe" / "agent.yaml").read_text())
    assert (scribe["runtime"]["kind"], scribe["runtime"]["system_prompt"], scribe["runtime"]["tools"]) == ("codex", "append", ["write"])


async def test_create_agent_naming_no_runtime_starts_from_the_default_runtimes_scaffold(tmp_path, monkeypatch) -> None:
    import yaml

    import impi.agent_tools as agent_tools

    async def fake_provision(url, admin_token, *, username, **kwargs):
        return BotCredentials(user_id="uid", username=username, token="minted")

    monkeypatch.setattr(agent_tools, "provision_mm_bot", fake_provision)
    settings = _create_agent_settings(tmp_path).model_copy(update={"default_runtime": "codex"})
    await CreateAgent().execute(_support_ctx(settings), {"name": "scribe", "role": "r"})
    data = yaml.safe_load((tmp_path / "profiles" / "agents" / "scribe" / "agent.yaml").read_text())
    assert "kind" not in data["runtime"]
    assert (data["runtime"]["system_prompt"], data["runtime"]["tools"]) == ("append", ["write"])
