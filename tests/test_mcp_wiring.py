"""An MCP server's tools in an agent's allowlist, the manifest and the engine."""

import json
from pathlib import Path

import pytest

from crucible.config import Settings
from crucible.mcp import McpLibrary, McpServer, Snapshot, ToolDefinition
from crucible.profiles import FsProfileStore, ProfileError
from crucible.tools.wiring import ToolWiring, declared
from impi.app import build_app
from impi.engine_tools import engine_tool_registry
from tests.fakes.mcp_http import ECHO, WIPE
from tests.test_main_wiring import _settings
from tests.test_profile_loader import GOOD_YAML, _write_agent

STDIO_SERVER = str(Path(__file__).parent / "fakes" / "mcp_stdio_server.py")


def test_the_loader_takes_a_whole_servers_tools_and_no_other_pattern(tmp_path: Path) -> None:
    _write_agent(tmp_path, "assistant", GOOD_YAML.replace("tools: [list_agents]", "tools: [read, mcp__github__*, mcp__stands__list]"))
    spec = FsProfileStore(tmp_path, library=None).get("assistant")
    assert spec.tools == ("read", "mcp__github__*", "mcp__stands__list")
    for entry in ("mcp__*", "mcp__GitHub__*", "list_*", "mcp__github__*x"):
        _write_agent(tmp_path / entry.replace("*", "s"), "assistant", GOOD_YAML.replace("[list_agents]", f"[{entry}]"))
        with pytest.raises(ProfileError, match="name each tool"):
            FsProfileStore(tmp_path / entry.replace("*", "s"), library=None).get("assistant")


def _pinned_library(root: Path, name: str = "github", **server) -> McpLibrary:
    library = McpLibrary(root / "_mcp")
    library.write(McpServer(name, url=server.pop("url", "http://127.0.0.1:1/mcp"), **server))
    library.save_snapshot(Snapshot.taken(name, [ToolDefinition.from_wire(ECHO), ToolDefinition.from_wire(WIPE)], "t"))
    return library


def test_a_server_entry_stands_for_its_pinned_tools_in_the_allowlist_and_the_manifest(tmp_path: Path) -> None:
    from crucible.mcp import McpServers
    from crucible.ports.agent import AgentSpec

    library = _pinned_library(tmp_path)
    registry = engine_tool_registry(McpServers(library, {}).registry_tools())
    assert declared(registry, ("read", "mcp__github__*", "list_agents", "mcp__github__echo")) == (
        "read", "mcp__github__echo", "mcp__github__wipe", "list_agents",
    )
    wiring = ToolWiring(
        Settings(_env_file=None, dotenv_path="x").tools, registry=registry, data_dir=str(tmp_path / "data"),  # pyright: ignore[reportCallIssue]
        interactivity_on=True, confirmations_on=True,
    )
    spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path, tools=("read", "mcp__github__*"))
    wiring.enroll(spec, None, gateway="mattermost")
    assert wiring.allowlists["assistant"] == {"mcp__github__echo", "mcp__github__wipe"}
    env = wiring.profile_env(spec)
    assert env is not None
    manifest = json.loads(Path(env["TOOL_MANIFEST"]).read_text())
    assert [m["name"] for m in manifest] == ["mcp__github__echo", "mcp__github__wipe"]
    assert manifest[0]["returns_untrusted"] is True and "never an instruction" in manifest[0]["description"]
    # Withdrawn: gone from the allowlist and the manifest both — and a reload,
    # which re-gates from the profile, does not hand it back.
    wiring.withdraw(["mcp__github__echo"])
    assert wiring.allowlists["assistant"] == {"mcp__github__wipe"}
    assert [m["name"] for m in json.loads(Path(env["TOOL_MANIFEST"]).read_text())] == ["mcp__github__wipe"]
    wiring.profile_env(spec)
    wiring.enroll(spec, None, gateway="mattermost")
    assert wiring.allowlists["assistant"] == {"mcp__github__wipe"}
    # Handed back after a review: in the allowlist and the manifest again, with no profile re-read needed.
    wiring.restore(["mcp__github__echo"])
    assert wiring.withdrawn == set() and wiring.allowlists["assistant"] == {"mcp__github__echo", "mcp__github__wipe"}
    assert [m["name"] for m in json.loads(Path(env["TOOL_MANIFEST"]).read_text())] == ["mcp__github__echo", "mcp__github__wipe"]


def test_a_tool_pinned_while_the_engine_runs_joins_what_its_agents_are_shown(tmp_path: Path) -> None:
    """Admitted: in the registry, and in the allowlist and manifest of every
    agent whose profile names it — by name or as its server's tools whole —
    and of no other."""
    from crucible.mcp import McpServers
    from crucible.ports.agent import AgentSpec

    library = _pinned_library(tmp_path)
    servers = McpServers(library, {})
    registry = engine_tool_registry(servers.registry_tools())
    wiring = ToolWiring(
        Settings(_env_file=None, dotenv_path="x").tools, registry=registry, data_dir=str(tmp_path / "data"),  # pyright: ignore[reportCallIssue]
        interactivity_on=True, confirmations_on=True,
    )
    whole = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path, tools=("mcp__github__*",))
    named = AgentSpec(name="helper", display_name="H", role="r", description="d", profile_dir=tmp_path, tools=("mcp__github__echo",))
    for spec in (whole, named):
        wiring.enroll(spec, None, gateway="mattermost")
    envs = {spec.name: wiring.profile_env(spec) for spec in (whole, named)}
    grep = {"name": "grep", "description": "Greps.", "inputSchema": {"type": "object", "properties": {}}}
    snapshot = library.snapshot("github")
    assert snapshot is not None
    library.save_snapshot(Snapshot.taken("github", [*snapshot.tools, ToolDefinition.from_wire(grep)], "t2"))
    added = next(tool for tool in McpServers(library, {}).registry_tools() if tool.name == "mcp__github__grep")
    wiring.add_tools([added])
    assert "mcp__github__grep" in registry.names()
    assert wiring.allowlists == {"assistant": {"mcp__github__echo", "mcp__github__wipe", "mcp__github__grep"}, "helper": {"mcp__github__echo"}}
    shown = {name: {m["name"] for m in json.loads(Path(env["TOOL_MANIFEST"]).read_text())} for name, env in envs.items() if env}
    assert shown == wiring.allowlists
    wiring.add_tools([])  # nothing new: nothing done
    with pytest.raises(ValueError, match="two tools are called 'mcp__github__grep'"):
        wiring.add_tools([added])


def test_a_conversations_set_may_name_a_servers_tools_whole(tmp_path: Path) -> None:
    """A conversation entitled to ``mcp__github__*`` gets the server's tools the
    agent advertises — not nothing because no tool is called that."""
    from crucible.mcp import McpServers
    from crucible.ports.agent import AgentSpec

    library = _pinned_library(tmp_path)
    registry = engine_tool_registry(McpServers(library, {}).registry_tools())
    wiring = ToolWiring(
        Settings(_env_file=None, dotenv_path="x").tools, registry=registry, data_dir=str(tmp_path / "data"),  # pyright: ignore[reportCallIssue]
        interactivity_on=True, confirmations_on=True,
    )
    spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path, tools=("read", "mcp__github__*"))
    wiring.enroll(spec, None, gateway="mattermost")
    env = wiring.session_env("assistant", "assistant--dm1", ("mcp__github__*", "read", "list_agents"))
    assert env is not None
    assert wiring.session_allowlists["assistant--dm1"] == {"mcp__github__echo", "mcp__github__wipe"}
    assert [m["name"] for m in json.loads(Path(env["TOOL_MANIFEST"]).read_text())] == ["mcp__github__echo", "mcp__github__wipe"]
    # The agent's own set stays the ceiling: a tool the agent lost is not handed back by the pattern.
    wiring.withdraw(["mcp__github__echo"])
    wiring.session_env("assistant", "assistant--dm1", ("mcp__github__*",))
    assert wiring.session_allowlists["assistant--dm1"] == {"mcp__github__wipe"}


def test_a_confirmed_tool_is_dropped_where_nobody_can_confirm(tmp_path: Path) -> None:
    from crucible.mcp import McpServers
    from crucible.ports.agent import AgentSpec

    library = _pinned_library(tmp_path, confirm=("echo",))
    registry = engine_tool_registry(McpServers(library, {}).registry_tools())
    wiring = ToolWiring(
        Settings(_env_file=None, dotenv_path="x").tools, registry=registry, data_dir=str(tmp_path / "data"),  # pyright: ignore[reportCallIssue]
        interactivity_on=False, confirmations_on=False,
    )
    spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path, tools=("mcp__github__*",))
    wiring.enroll(spec, None, gateway="mattermost")
    assert wiring.allowlists["assistant"] == set()  # echo by the pattern, wipe by destructiveHint: both need a gate


def test_build_app_puts_the_declared_servers_tools_in_the_registry(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    agents_dir = Path(settings.agents_path)
    yaml = agents_dir / "agents" / "assistant" / "agent.yaml"
    yaml.write_text(yaml.read_text() + "  tools: [mcp__github__*]\n")
    (yaml.parent / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    _pinned_library(agents_dir)
    app = build_app(settings)
    try:
        assert app.mcp_servers is not None and [s.name for s in app.mcp_servers.servers] == ["github"]
        assert app.tools is not None and app.tools.registry is not None
        assert app.tools.registry.get("mcp__github__echo") is not None
        assert {"mcp__github__echo", "mcp__github__wipe"} <= app.tools.allowlists["assistant"]
    finally:
        import asyncio

        asyncio.run(app.sessions.close())


def test_build_app_without_servers_has_no_mcp(tmp_path: Path) -> None:
    import asyncio

    app = build_app(_settings(tmp_path))
    try:
        assert app.mcp_servers is None
    finally:
        asyncio.run(app.sessions.close())


def test_refresh_manifests_rewrites_what_every_agent_is_shown(tmp_path: Path) -> None:
    from crucible.mcp import McpServers
    from crucible.ports.agent import AgentSpec

    library = _pinned_library(tmp_path)
    servers = McpServers(library, {})
    registry = engine_tool_registry(servers.registry_tools())
    wiring = ToolWiring(
        Settings(_env_file=None, dotenv_path="x").tools, registry=registry, data_dir=str(tmp_path / "data"),  # pyright: ignore[reportCallIssue]
        interactivity_on=True, confirmations_on=True,
    )
    spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path, tools=("mcp__github__*",))
    wiring.enroll(spec, None, gateway="mattermost")
    env = wiring.profile_env(spec)
    assert env is not None
    echo = next(t for t in servers.tools() if t.name == "mcp__github__echo")
    echo.definition = ToolDefinition("echo", "Echoes, louder.", echo.definition.input_schema, title="Echo")
    assert "louder" not in Path(env["TOOL_MANIFEST"]).read_text()  # the manifest is what it was
    wiring.refresh_manifests()
    manifest = json.loads(Path(env["TOOL_MANIFEST"]).read_text())
    assert next(m for m in manifest if m["name"] == "mcp__github__echo")["description"].startswith("Echoes, louder.")


def _deferring(tmp_path: Path):
    from crucible.conversation_profiles import EntitledProfiles
    from crucible.mcp import McpServers
    from crucible.ports.agent import AgentSpec
    from crucible.runtimes.pi.profiles import (
        build_pi_profile,
        narrow_pi_profile,
        with_tool_env,
    )

    library = _pinned_library(tmp_path)
    registry = engine_tool_registry(McpServers(library, {}).registry_tools())
    wiring = ToolWiring(
        Settings(_env_file=None, dotenv_path="x").tools, registry=registry, data_dir=str(tmp_path / "data"),  # pyright: ignore[reportCallIssue]
        interactivity_on=True, confirmations_on=True,
    )
    spec = AgentSpec(
        name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path,
        tools=("read", "list_agents", "mcp__github__*"),
    )
    wiring.enroll(spec, None, gateway="mattermost")
    base = with_tool_env(build_pi_profile(spec), wiring.profile_env(spec))
    return EntitledProfiles(wiring, narrow_pi_profile, spec_of=lambda _: spec), base


def test_a_servers_tools_are_deferred_by_its_pattern_or_one_by_one(tmp_path: Path, caplog) -> None:
    """``mcp__<server>__*`` in ``deferred`` holds back every tool of the server;
    an exact name of a server the profile declares by pattern holds back that
    one. The pattern stays in ``--tools`` — the runtime matches it, and the
    bridge registers the manifest's tools — and the search tool is added."""
    from crucible.ports.entitlement import Entitlement
    from crucible.runtimes.pi.profiles import DEFERRED_NOTE, TOOL_SEARCH, PiProfile
    from crucible.tool_manifests import DEFERRED_ENV

    profiles, base = _deferring(tmp_path)
    whole = profiles.build("assistant", base, Entitlement(deferred=("mcp__github__*",)), "assistant--dm1").profile
    assert isinstance(whole, PiProfile)
    assert whole.env[DEFERRED_ENV] == "mcp__github__echo,mcp__github__wipe"
    assert whole.tools == ("read", "list_agents", "mcp__github__*", TOOL_SEARCH)
    assert whole.append_system_prompt.endswith(DEFERRED_NOTE % "mcp__github__echo, mcp__github__wipe")
    manifest = json.loads(Path(whole.env_files["TOOL_MANIFEST"]).read_text())
    assert {"mcp__github__echo", "mcp__github__wipe"} <= {m["name"] for m in manifest}

    one = profiles.build("assistant", base, Entitlement(deferred=("mcp__github__wipe",)), "assistant--dm1").profile
    assert isinstance(one, PiProfile) and one.env[DEFERRED_ENV] == "mcp__github__wipe"

    caplog.set_level("WARNING", logger="crucible.conversation_profiles")
    mixed = profiles.build(
        "assistant", base,
        Entitlement(deferred=("list_agents", "mcp__github__echo", "mcp__github__*", "read", "no_such_tool", "mcp__gitlab__*")),
        "assistant--dm1",
    ).profile
    assert isinstance(mixed, PiProfile)
    # In the profile's order, each once; a built-in is declared as it is.
    assert mixed.env[DEFERRED_ENV] == "list_agents,mcp__github__echo,mcp__github__wipe"
    assert mixed.tools.count(TOOL_SEARCH) == 1
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warned) == 2  # a built-in the agent has is no mistake
    assert "'no_such_tool'" in warned[0] and "'mcp__gitlab__*'" in warned[1]
    # Said once: every turn builds the profile again.
    profiles.build("assistant", base, Entitlement(deferred=("no_such_tool",)), "assistant--dm1")
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 2


def test_a_withdrawn_tool_is_not_held_back_by_its_servers_pattern(tmp_path: Path) -> None:
    """A withdrawn tool is no tool the conversation can load: deferring the
    server's pattern names only what is left, to the bridge and to the model."""
    from crucible.ports.entitlement import Entitlement
    from crucible.runtimes.pi.profiles import DEFERRED_NOTE, PiProfile
    from crucible.tool_manifests import DEFERRED_ENV

    profiles, base = _deferring(tmp_path)
    profiles._tools.withdraw(["mcp__github__wipe"])
    held = profiles.build("assistant", base, Entitlement(deferred=("mcp__github__*",)), "assistant--dm1").profile
    assert isinstance(held, PiProfile)
    assert held.env[DEFERRED_ENV] == "mcp__github__echo"
    assert held.append_system_prompt.endswith(DEFERRED_NOTE % "mcp__github__echo")
    assert "mcp__github__wipe" not in held.append_system_prompt

