"""Composition smoke: build_app wires everything from Settings, no network."""

import asyncio
import dataclasses
from pathlib import Path

import aiohttp
import pytest
from pydantic import ValidationError

import impi.app as impi_app
from crucible.flows.coalescer import MessageCoalescer
from crucible.flows.tracers import TracerByGateway
from crucible.gateways import LeasedGateway
from crucible.gateways.mattermost import MattermostChatClient, MattermostGateway
from crucible.ports.chat.gateway import GATEWAY_MATTERMOST, GATEWAY_SLACK
from crucible.ports.chat.types import (
    KIND_THREAD,
    ConversationRef,
    IncomingMessage,
    PostSnippet,
)
from crucible.process_scopes import AgentProcessScopes
from crucible.runtimes.pi.profiles import PiProfile
from crucible.runtimes.pi.runtime import PiRuntime
from crucible.runtimes.pi.session import PiResult
from crucible.store.sql import SqlStore, sqlite_url
from crucible.testing.chat import FakeChat
from impi.app import App, build_app
from impi.config import ImpiSettings as Settings
from impi.engine_tools import engine_tool_registry
from impi.profiles import build_model_env
from impi.runtimes import RuntimeRouter, build_pi_extensions

AGENT_YAML = """\
name: assistant
role: personal-assistant
runtime:
  provider: openai-codex
  model: gpt-5.5
"""


def _agents_dir(tmp_path: Path) -> Path:
    agent_dir = tmp_path / "agents-dir" / "agents" / "assistant"
    agent_dir.mkdir(parents=True)
    (agent_dir / "agent.yaml").write_text(AGENT_YAML, encoding="utf-8")
    (agent_dir / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    return tmp_path / "agents-dir"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        dotenv_path=str(tmp_path / "no-such.env"),
        agents_path=str(_agents_dir(tmp_path)),
        data_dir=str(tmp_path / "data"),
        mattermost_url="http://localhost:8065",
        mattermost_token="token",
    )


def test_build_app_wires_the_graph(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path))

    assert isinstance(app, App)
    unit = app.units[0]
    assert unit.spec.name == "assistant"
    assert unit.flow._agent_name == "assistant"
    assert isinstance(unit.flow._profile, PiProfile)
    assert unit.flow._profile.model == "gpt-5.5"
    # A bot's websocket is a connection the platform pushes into: it runs
    # under the store's lease, in one engine process at a time.
    assert list(unit.gateways) == ["mattermost"]
    assert isinstance(unit.gateways["mattermost"], LeasedGateway)
    gateway = unit.gateways["mattermost"].gateway
    assert isinstance(gateway, MattermostGateway)
    assert isinstance(gateway._sink, MessageCoalescer)
    assert gateway._sink._flow is unit.flow
    assert isinstance(gateway._chat, MattermostChatClient)
    assert gateway._directory is app.registry
    assert (tmp_path / "data" / "impi.db").exists()
    assert isinstance(app.sessions, SqlStore)
    assert app.tool_server is not None  # tools enabled by default
    # per-agent tool token + manifest path are injected into the profile env
    assert unit.flow._profile.env.get("TOOL_TOKEN")
    assert unit.flow._profile.env["TOOL_URL"].startswith("http://127.0.0.1")
    # The manifest is a file, so it rides in env_files: a host with its own
    # filesystem is handed the content, not this side's path.
    assert unit.flow._profile.env_files["TOOL_MANIFEST"].endswith("assistant.json")
    asyncio.run(app.sessions.close())


def test_build_app_skips_agents_without_tokens(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    dev_dir = Path(settings.agents_path) / "agents" / "developer"
    dev_dir.mkdir(parents=True)
    (dev_dir / "agent.yaml").write_text(
        AGENT_YAML.replace("assistant", "developer"), encoding="utf-8"
    )
    (dev_dir / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")

    # No AGENTS_MM_TOKEN__DEVELOPER anywhere -> developer is skipped, assistant
    # rides the MATTERMOST_TOKEN fallback.
    app = build_app(settings)
    assert [u.spec.name for u in app.units] == ["assistant"]
    assert isinstance(app.sessions, SqlStore)
    asyncio.run(app.sessions.close())

    monkeypatch.setenv("AGENTS_MM_TOKEN__DEVELOPER", "dev-token")
    app2 = build_app(settings)
    assert [u.spec.name for u in app2.units] == ["assistant", "developer"]
    assert isinstance(app2.sessions, SqlStore)
    asyncio.run(app2.sessions.close())


def test_build_app_runs_a_headless_agent_with_no_gateway_and_gives_every_agent_the_engines_door(tmp_path: Path, monkeypatch) -> None:
    from crucible.gateways.delegation import (
        DelegationChatClient,
        TrustedDelegationChatClient,
    )
    from crucible.ports.chat.gateway import GATEWAY_DELEGATION

    settings = _settings(tmp_path)
    coder_dir = Path(settings.agents_path) / "agents" / "coder"
    coder_dir.mkdir(parents=True)
    (coder_dir / "agent.yaml").write_text(
        AGENT_YAML.replace("assistant", "coder") + "  delegation_session: per_conversation\nheadless: true\n", encoding="utf-8",
    )
    (coder_dir / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    (Path(settings.agents_path) / "agents" / "assistant" / "agent.yaml").write_text(
        AGENT_YAML + "  trusted_agents: [coder]\n", encoding="utf-8",
    )
    (Path(settings.agents_path) / "agents" / "assistant" / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    # No token for coder is needed — and one that is set changes nothing: it is reached by a task.
    monkeypatch.setenv("AGENTS_MM_TOKEN__CODER", "unused-token")
    app = build_app(settings)
    try:
        assert [u.spec.name for u in app.units] == ["assistant", "coder"]
        coder = next(u for u in app.units if u.spec.name == "coder")
        assert coder.gateways == {}  # nobody talks to it
        assert app.sinks_by_agent["coder"].default == GATEWAY_DELEGATION
        assert isinstance(app.sinks_by_agent["coder"].chat, DelegationChatClient)
        # An agent with a platform has the door beside it, so a task's turn never
        # posts to its platform by mistake.
        assistant = app.sinks_by_agent["assistant"]
        assert assistant.default == "mattermost" and isinstance(assistant.gateways[GATEWAY_DELEGATION], DelegationChatClient)
        assert isinstance(assistant.gateways["trusted-delegation"], TrustedDelegationChatClient)
        assert app.delegation is not None
        # Whom an agent trusts is read from its profile as it is now.
        trust_for, session_for = app.delegation._trust_for, app.delegation._session_for  # noqa: SLF001
        assert trust_for is not None and session_for is not None
        assert trust_for("assistant", "coder") is not None and trust_for("assistant", "support") is None
        assert session_for("coder") == "per_conversation"
        assert app.tools is not None and GATEWAY_DELEGATION in app.tools.gateway_caps["coder"]
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_gate_tools_drops_tools_missing_a_capability() -> None:
    from crucible.tools.base import CAP_CHAT_ADMIN, CAP_FORMS, CAP_WIDGETS
    from crucible.tools.wiring import _gate_tools

    reg = engine_tool_registry()
    slack_caps = frozenset({CAP_WIDGETS, CAP_FORMS})  # a Slack agent: no chat_admin
    kept, dropped = _gate_tools(
        reg, ("list_agents", "create_channel", "ask_user_buttons", "read"), slack_caps
    )
    assert "ask_user_buttons" in kept  # needs widgets (present)
    assert "list_agents" in kept  # requires nothing
    assert "read" not in kept  # a pi builtin, not a typed tool -> ignored
    assert "create_channel" not in kept  # needs chat_admin (absent)
    assert dropped["create_channel"] == frozenset({CAP_CHAT_ADMIN})


async def test_build_app_picks_slack_gateway_when_configured(tmp_path: Path) -> None:
    # gateway=slack + both Slack tokens -> the agent runs on Slack, not Mattermost.
    settings = _settings(tmp_path).model_copy(
        update={"gateway": "slack", "slack_bot_token": "xoxb-x", "slack_app_token": "xapp-x"}
    )
    app = build_app(settings)
    try:
        from crucible.gateways.slack import PROMPT_HINT, SlackGateway

        assert isinstance(app.units[0].gateways["slack"], LeasedGateway)
        assert isinstance(app.units[0].gateways["slack"].gateway, SlackGateway)
        profile = app.units[0].flow._profile
        assert isinstance(profile, PiProfile)
        # the Slack agent's system prompt gets Slack's formatting rules (the
        # runtime puts the envelope note ahead of them)...
        assert profile.append_system_prompt == PROMPT_HINT and profile.envelope_note
        # ...and a Slack-only deployment builds no HTTP callback receiver.
        assert app.integrations is None
    finally:
        await app.units[0].gateways["slack"].stop()  # close the socket handler's aiohttp session
        await app.sessions.close()


def test_mattermost_agent_gets_only_the_envelope_note_and_builds_the_receiver(tmp_path: Path) -> None:
    # The default MM agent needs no formatting hint (Markdown is native), so its
    # system prompt suffix is the envelope note alone; its HTTP callback
    # receiver is built.
    app = build_app(_settings(tmp_path))
    profile = app.units[0].flow._profile
    assert isinstance(profile, PiProfile)
    assert profile.append_system_prompt == "" and profile.envelope_note
    assert app.integrations is not None
    assert isinstance(app.sessions, SqlStore)
    asyncio.run(app.sessions.close())


def test_skills_override_reaches_the_agent_profile(tmp_path: Path, monkeypatch) -> None:
    # AGENTS_SKILLS__<AGENT> flows through the store into the built profile, and the
    # bare name resolves to the agent's own skills/<name>.
    monkeypatch.setenv("AGENTS_SKILLS__ASSISTANT", "note-taker")
    app = build_app(_settings(tmp_path))
    profile = app.units[0].flow._profile
    assert isinstance(profile, PiProfile)
    skill_dir = tmp_path / "agents-dir" / "agents" / "assistant" / "skills" / "note-taker"
    assert profile.skills == (str(skill_dir.resolve()),)
    assert isinstance(app.sessions, SqlStore)
    asyncio.run(app.sessions.close())


def test_build_model_env_empty_for_subscription_mode(tmp_path: Path) -> None:
    # Subscription mode: LLM_* are empty, pi authenticates itself — no env forwarded.
    assert build_model_env(_settings(tmp_path)) == {}


def test_build_model_env_forwards_custom_endpoint(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(
        update={
            "llm_base_url": "https://llm.local",
            "llm_api_key": "k",
            "llm_model": "m",
            "llm_verify_ssl": False,
        }
    )
    env = build_model_env(settings)
    assert env["LLM_BASE_URL"] == "https://llm.local"
    assert env["LLM_API_KEY"] == "k"
    assert env["LLM_MODEL"] == "m"
    assert env["NODE_TLS_REJECT_UNAUTHORIZED"] == "0"


def test_build_model_env_gives_an_agent_its_own_endpoint_in_place_of_the_deployments(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENTS_LLM_API_KEY__CODER", "cloud-key")
    monkeypatch.setenv("AGENTS_LLM_MODEL__CODER", "large")
    settings = _settings(tmp_path).model_copy(update={"llm_base_url": "https://llm.local", "llm_api_key": "k", "llm_model": "m"})
    assert build_model_env(settings, "coder") == {"LLM_BASE_URL": "https://llm.local", "LLM_API_KEY": "cloud-key", "LLM_MODEL": "large"}
    assert build_model_env(settings, "assistant") == build_model_env(settings) == {"LLM_BASE_URL": "https://llm.local", "LLM_API_KEY": "k", "LLM_MODEL": "m"}


def test_an_agents_own_model_key_is_in_its_profile_env_and_in_no_other_agents(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    coder_dir = Path(settings.agents_path) / "agents" / "coder"
    coder_dir.mkdir(parents=True)
    (coder_dir / "agent.yaml").write_text(AGENT_YAML.replace("assistant", "coder") + "headless: true\n", encoding="utf-8")
    (coder_dir / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    monkeypatch.setenv("AGENTS_LLM_API_KEY__CODER", "cloud-key")
    app = build_app(settings)
    try:
        by_name = {u.spec.name: u.flow.profile for u in app.units}
        coder, assistant = by_name["coder"], by_name["assistant"]
        assert isinstance(coder, PiProfile) and isinstance(assistant, PiProfile)
        assert coder.env["LLM_API_KEY"] == "cloud-key"
        assert "LLM_API_KEY" not in assistant.env  # the deployment has none, and coder's is coder's
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_build_pi_extensions_bundles_engine_first_then_the_named_agents_extensions(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path).model_copy(update={"runtime_extensions": "custom"})
    ext = Path(settings.agents_path) / "_extensions" / "custom"
    ext.mkdir(parents=True)
    (ext / "index.ts").write_text("// ext", encoding="utf-8")

    paths = build_pi_extensions(settings)
    # The engine's own tool bridge is bundled with the driver and always first...
    assert paths[0].endswith("runtimes/pi/extension/index.ts")
    assert Path(paths[0]).is_file()  # it really ships in the tree
    # ...and a custom extension in the agents directory is appended.
    assert any(p.endswith("_extensions/custom/index.ts") for p in paths[1:])


def test_build_pi_extensions_is_just_the_bundle_without_agents_extensions(tmp_path: Path) -> None:
    # No _extensions dir in the agents directory -> only the bundled engine bridge.
    paths = build_pi_extensions(_settings(tmp_path))
    assert len(paths) == 1
    assert paths[0].endswith("runtimes/pi/extension/index.ts")


def test_a_reloaded_profile_updates_the_servers_allowlist(tmp_path: Path) -> None:
    # A tool added to a profile and hot-reloaded must be callable, not just
    # advertised: the tool server 403s on anything outside this mapping.
    from crucible.config import ToolSettings
    from crucible.ports.agent import AgentSpec
    from crucible.tools.wiring import ToolWiring

    wiring = ToolWiring(
        ToolSettings(
            enabled=True, server_host="127.0.0.1", server_port=8422, max_grant_s=900
        ),
        registry=engine_tool_registry(), data_dir=str(tmp_path), interactivity_on=True,
    )
    before = AgentSpec(
        name="assistant", display_name="A", role="r", description="d",
        profile_dir=tmp_path, tools=("list_agents",),
    )
    wiring.enroll(before, None)
    assert wiring.allowlists["assistant"] == frozenset({"list_agents"})

    after = dataclasses.replace(before, tools=("list_agents", "ask_user_buttons"))
    wiring.profile_env(after)

    assert wiring.allowlists["assistant"] == frozenset({"list_agents", "ask_user_buttons"})


def test_build_app_wires_the_scheduler(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path))

    assert app.scheduler is not None
    # The store is the same file the sessions live in — one database, one writer.
    assert app.scheduler._store is app.sessions


def test_the_scheduler_can_be_turned_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")

    app = build_app(_settings(tmp_path))

    assert app.scheduler is None
    # The screen stays bound to /tasks so the command still answers for itself
    # rather than falling through to an agent that cannot read the schedule.
    assert app.screens.handles("tasks")


async def test_the_scheduler_dispatches_through_the_agents_own_sink(tmp_path: Path) -> None:
    # The seam that matters: a scheduled turn takes the same path a command
    # does, and comes back with the outcome.
    from crucible.flows.coalescer import MessageCoalescer
    from crucible.interactions import AgentSink
    from crucible.ports.chat.flow import TurnOutcome
    from crucible.ports.engine_turn import DispatchError, TurnRequest
    from crucible.testing.chat import FakeChat
    from impi.scheduling import SinkTurnDispatcher

    class Answering:
        def __init__(self) -> None:
            self.batches: list = []

        async def handle_batch(self, msgs, chat) -> TurnOutcome:
            self.batches.append(msgs)
            return TurnOutcome.REPLIED

    flow = Answering()
    chat = FakeChat()
    sinks = {"assistant": AgentSink(sink=MessageCoalescer(flow), gateways={"mattermost": chat}, default="mattermost")}
    dispatcher = SinkTurnDispatcher(sinks)

    result = await dispatcher.run_turn(
        TurnRequest(
            agent="assistant", channel_id="ch1", conversation_id="root1", kind="thread",
            text="the digest, please", message_id="sched-abc", username="roman",
        )
    )

    assert result.outcome is TurnOutcome.REPLIED
    assert result.text == ""  # posted into the conversation, not returned
    (message,) = flow.batches[0]
    assert message.synthetic and message.mentioned  # addressed, not typed
    assert message.ref.thread_root_id == "root1"  # a thread task answers in its thread
    assert message.username == "roman"

    with pytest.raises(DispatchError, match="not running"):
        await dispatcher.run_turn(
            TurnRequest(agent="nobody", channel_id="c", conversation_id="c", kind="dm",
                        text="hi", message_id="sched-x")
        )


async def test_an_engine_turn_whose_answer_is_asked_back_posts_nothing_and_returns_it(tmp_path: Path) -> None:
    from crucible.interactions import AgentSink
    from crucible.ports.chat.flow import TurnOutcome
    from crucible.ports.engine_turn import REPLY_RETURN, TurnRequest
    from crucible.testing.chat import FakeChat
    from impi.scheduling import SinkTurnDispatcher

    class Answering:
        async def handle_batch(self, msgs, chat) -> TurnOutcome:
            (msg,) = msgs
            msg.turn.flag("checked")
            await chat.post_reply(msg.ref, '```json\n{"ok": true, "n": 2}\n```')
            return TurnOutcome.REPLIED

    chat = FakeChat()
    sinks = {"assistant": AgentSink(sink=MessageCoalescer(Answering()), gateways={"mattermost": chat}, default="mattermost")}
    dispatcher = SinkTurnDispatcher(sinks)

    result = await dispatcher.run_turn(
        TurnRequest(
            agent="assistant", channel_id="ch1", conversation_id="root1", kind="thread",
            text="check it", message_id="step-1", username="pipeline", reply=REPLY_RETURN,
            cwd=str(tmp_path / "step-1"), output_schema={"type": "object", "required": ["ok"]},
        )
    )

    assert result.outcome is TurnOutcome.REPLIED
    assert result.text == '```json\n{"ok": true, "n": 2}\n```' and result.data == {"ok": True, "n": 2}
    assert result.flags == frozenset({"checked"})
    assert chat.replies == []  # nothing reached the conversation


async def test_an_engine_turn_nobody_waits_in_says_so_to_its_tools_and_returns_what_waited(tmp_path: Path) -> None:
    """The step of a program: the scope the turn runs under says nobody waits,
    and what the turn's tools left waiting on a person comes back with the
    result, as the engine saw it."""
    from crucible.interactions import AgentSink
    from crucible.ports.chat.flow import TurnOutcome
    from crucible.ports.engine_turn import (
        AWAITING_CONFIRMATION,
        REPLY_RETURN,
        Awaiting,
        TurnRequest,
    )
    from crucible.ports.turn import TurnScope
    from crucible.testing.chat import FakeChat
    from impi.scheduling import SinkTurnDispatcher

    waited = Awaiting(kind=AWAITING_CONFIRMATION, tool="transition_issue", args={"issue": "IPA-7"})
    seen: list[bool] = []

    class Gated:
        async def handle_batch(self, msgs, chat) -> TurnOutcome:
            (msg,) = msgs
            seen.append(msg.turn.nobody_waits)
            if msg.turn.nobody_waits:
                msg.turn.add_awaiting(waited)
            await chat.post_reply(msg.ref, "I need IPA-7 moved to Done confirmed")
            return TurnOutcome.REPLIED

    chat = FakeChat()
    sinks = {"assistant": AgentSink(sink=MessageCoalescer(Gated()), gateways={"mattermost": chat}, default="mattermost")}
    dispatcher = SinkTurnDispatcher(sinks)
    request = TurnRequest(
        agent="assistant", channel_id="ch1", conversation_id="root1", kind="thread",
        text="close IPA-7", message_id="step-1", username="pipeline", reply=REPLY_RETURN, nobody_waits=True,
    )

    result = await dispatcher.run_turn(request)
    assert result.awaiting == (waited,)
    assert result.text == "I need IPA-7 moved to Done confirmed"
    # A request with a scope of its own is told the same; one that is attended returns nothing waiting.
    result = await dispatcher.run_turn(dataclasses.replace(request, message_id="step-2", turn=TurnScope(turn_id="x")))
    assert result.awaiting == (waited,)
    result = await dispatcher.run_turn(dataclasses.replace(request, message_id="step-3", nobody_waits=False))
    assert result.awaiting == () and seen == [True, True, False]


def test_an_engine_agent_is_told_where_the_engine_is_even_with_tools_off(
    tmp_path: Path,
) -> None:
    # add_env carries the engine's paths (engine_agent_env) for its own agents. Losing
    # it when the typed-tool server is off would leave support with no idea
    # where the docs and the source are — the one thing it always needs.
    from crucible.config import ToolSettings
    from crucible.ports.agent import AgentSpec
    from crucible.tools.wiring import ToolWiring

    wiring = ToolWiring(
        ToolSettings(
            enabled=False, server_host="127.0.0.1", server_port=8422, max_grant_s=900
        ),
        data_dir=str(tmp_path), interactivity_on=True,
    )
    spec = AgentSpec(
        name="support", display_name="S", role="r", description="d",
        profile_dir=tmp_path, tools=("read",),
    )
    wiring.enroll(spec, None)  # early-returns: no registry
    wiring.add_env("support", {"IMPI_ROOT": "/app", "AGENTS_PATH": "/app/agents"})

    env = wiring.profile_env(spec)

    # Its own name travels whatever else does — enrolling is what tells an agent
    # who it is, and that must not depend on whether it has typed tools.
    assert env == {
        "AGENT_NAME": "support", "IMPI_ROOT": "/app", "AGENTS_PATH": "/app/agents"
    }
    assert wiring.profile_env(
        dataclasses.replace(spec, name="assistant")
    ) is None  # an ordinary agent still gets nothing


def test_the_composed_engine_tells_its_own_agent_where_the_engine_and_its_library_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The library is an installed package, not a directory of the checkout:
    # support reads its source and its pages where this environment has it.
    from impi.profiles import CRUCIBLE_ROOT, IMPI_ROOT, engine_agent_env

    settings = _settings(tmp_path)
    assert engine_agent_env(settings.agents_path) == {
        "AGENTS_PATH": settings.agents_path, "IMPI_ROOT": str(IMPI_ROOT), "CRUCIBLE_ROOT": str(CRUCIBLE_ROOT),
    }
    assert (CRUCIBLE_ROOT / "__init__.py").is_file() and (CRUCIBLE_ROOT / "flows").is_dir()
    assert (IMPI_ROOT / "packages" / "impi").is_dir()

    monkeypatch.setenv("AGENTS_MM_TOKEN__SUPPORT", "support-token")
    app = build_app(settings)
    try:
        by_name = {unit.spec.name: unit.flow._profile for unit in app.units}
        assistant, support = by_name["assistant"], by_name["support"]
        assert isinstance(assistant, PiProfile) and isinstance(support, PiProfile)
        for name, value in engine_agent_env(settings.agents_path).items():
            assert support.env[name] == value, name
            assert name not in assistant.env, name  # a user's agent is not handed the engine's paths
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


# --- the tool widget under a reply --------------------------------------------


async def _closed(app) -> None:
    for unit in app.units:
        for gateway in unit.gateways.values():
            stop = getattr(gateway, "stop", None)
            if stop is not None:
                await stop()
    await app.sessions.close()


async def test_the_tool_trace_is_wired_in_by_default_and_its_screen_is_unlisted(
    tmp_path: Path,
) -> None:
    from crucible.interactions import TRACE_SCREEN, ToolTrace

    app = build_app(_settings(tmp_path))
    try:
        assert isinstance(app.tracer, ToolTrace)
        tracer = app.units[0].flow._tracer
        assert isinstance(tracer, TracerByGateway) and tracer._default is app.tracer  # the widget, behind the doors' own
        # Clicks route to the screen; nobody is offered it as a panel.
        assert app.screens.get(TRACE_SCREEN) is not None
        assert TRACE_SCREEN not in app.screens.names()
    finally:
        await _closed(app)


async def test_the_tool_trace_can_be_switched_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from crucible.interactions import TRACE_SCREEN

    app = build_app(_settings(tmp_path).model_copy(update={"tool_trace_enabled": False}))
    try:
        assert app.tracer is None
        tracer = app.units[0].flow._tracer
        assert isinstance(tracer, TracerByGateway) and tracer._default is None
        # The screen stays: a button posted before the switch must still open.
        assert app.screens.get(TRACE_SCREEN) is not None
    finally:
        await _closed(app)
    # Nor does the http journal keep records with the trace off: the setting is one.
    monkeypatch.setenv("HTTP_CALLER_TOKEN__PORTAL", "tok-portal")
    app = build_app(_settings(tmp_path / "http").model_copy(update={"tool_trace_enabled": False, "gateway": "http"}))
    try:
        assert app.http_hub is not None and app.http_hub.turns._traces is None
    finally:
        await _closed(app)


async def test_no_interactivity_means_no_tool_trace(tmp_path: Path) -> None:
    # Without a dispatcher the button would be dead, and a dead control is
    # worse than no widget at all.
    app = build_app(_settings(tmp_path).model_copy(update={"integrations_enabled": False}))
    try:
        assert app.tracer is None
    finally:
        await _closed(app)


async def test_a_replica_owns_its_conversations_and_carries_the_internal_routes(tmp_path: Path) -> None:
    """REPLICA_URL + REPLICA_TOKEN: the http hub runs (there is no http agent)
    for the replicas' own routes, every flow is served through ownership, the
    tokens the gate mints name this replica, and a heartbeat says it is alive."""
    from crucible.flows.owned import OwnedFlow
    from crucible.gateways.http.internal import (
        CARD_FORM_PATH,
        CLICKS_PATH,
        MAY_ANSWER_PATH,
        TURNS_PATH,
    )
    from crucible.ports.replica import REPLICA_LEASE_PREFIX

    settings = _settings(tmp_path).model_copy(
        update={"replica_url": "http://10.0.0.5:8428", "replica_token": "shared"}  # model_copy skips validation
    )
    app = build_app(settings)
    try:
        assert app.heartbeat is not None and app.forwarder is not None
        assert app.http_hub is not None and app.ws_hub is None
        assert {r.path for r in app.http_hub._routes} == {TURNS_PATH, CLICKS_PATH, MAY_ANSWER_PATH, CARD_FORM_PATH}
        unit = app.units[0]
        coalescer = app.sinks_by_agent["assistant"].sink
        assert isinstance(coalescer, MessageCoalescer)
        served = coalescer._flow
        assert isinstance(served, OwnedFlow) and served._flow is unit.flow
        assert served._replica.url == "http://10.0.0.5:8428"
        assert served._forwarded == {"mattermost", "slack"}
        gate = app.integrations._dispatcher._replica if app.integrations else None  # type: ignore[union-attr]
        assert gate is served._replica
        await app.heartbeat.beat()
        assert await app.sessions.replica_url(served._replica.id) == "http://10.0.0.5:8428"  # type: ignore[attr-defined]
        assert len(served._replica.id) == 8
        await app.sessions.release_lease(REPLICA_LEASE_PREFIX + served._replica.id, served._replica.url)  # type: ignore[attr-defined]
    finally:
        await app.forwarder.aclose()  # type: ignore[union-attr]
        await app.sessions.close()


async def test_one_token_without_the_other_is_not_a_replica(tmp_path: Path, caplog) -> None:
    app = build_app(_settings(tmp_path).model_copy(update={"replica_token": "shared"}))
    try:
        assert app.heartbeat is None and app.forwarder is None and app.http_hub is None
        assert "REPLICA_URL and REPLICA_TOKEN must both be set" in caplog.text  # the operator is told
        coalescer = app.sinks_by_agent["assistant"].sink
        assert isinstance(coalescer, MessageCoalescer) and coalescer._flow is app.units[0].flow
    finally:
        await app.sessions.close()


async def test_build_app_puts_an_agent_on_the_http_hub(tmp_path: Path, monkeypatch) -> None:
    # gateway=http + a registered caller -> the agent is served by the http hub:
    # its tool activity goes to the caller's journal, not to a chat widget.
    from crucible.gateways.http import HttpChatClient, HttpGateway

    monkeypatch.setenv("HTTP_CALLER_TOKEN__PORTAL", "tok-portal")
    settings = _settings(tmp_path).model_copy(update={"gateway": "http"})
    app = build_app(settings)
    try:
        assert app.http_hub is not None and app.ws_hub is None
        unit = app.units[0]
        assert isinstance(unit.gateways["http"], HttpGateway)
        from crucible.flows.tracers import TracerByGateway

        tracer = unit.flow._tracer
        assert isinstance(tracer, TracerByGateway) and tracer._by_gateway["http"] is app.http_hub.turns  # the journal
        assert app.http_hub.turns._cards is app.sessions  # held cards go in the store: every replica shows them
        assert app.http_hub.turns._traces is app.sessions  # and a turn's calls, read back by token after the journal
        assert unit.flow._turns is not None  # a caller's TurnScope has somewhere to go
        sink, chat = app.http_hub._agents["assistant"]
        assert isinstance(chat, HttpChatClient)
        assert hasattr(sink, "submit_tracked")
    finally:
        await app.sessions.close()


async def test_build_app_puts_an_agent_on_the_ws_hub_its_services_may_follow(tmp_path: Path, monkeypatch) -> None:
    # gateway=ws: the hub answers cards through the dispatcher, grants the
    # deltas and takes the folders the operator gave each service, and no
    # chat widget is drawn beside a turn its service follows.
    monkeypatch.setenv("WS_SERVICE_TOKEN__DESK", "tok-desk")
    monkeypatch.setenv("WS_SERVICE_DELTAS__DESK", "text")
    monkeypatch.setenv("WS_SERVICE_ROOTS__DESK", str(tmp_path / "projects"))
    (tmp_path / "projects").mkdir()
    app = build_app(_settings(tmp_path).model_copy(update={"gateway": "ws", "ws_port": 0}))
    hub = app.ws_hub
    assert hub is not None
    await hub.start()
    try:
        async with aiohttp.ClientSession() as session, session.ws_connect(
            f"http://127.0.0.1:{hub.port}/ws", headers={"Authorization": "Bearer tok-desk"},
        ) as ws, asyncio.timeout(5):
            # The deltas the operator allowed, and no more.
            await ws.send_json({"type": "hello", "protocol": 2, "features": ["turns", "deltas.text", "deltas.thoughts"]})
            assert (await ws.receive_json())["features"] == ["turns", "deltas.text"]
            # Its roots: a folder outside them is refused, not "no roots at all".
            await ws.send_json({"type": "message", "agent": "assistant", "conversation_id": "c1", "text": "hi", "cwd": str(tmp_path)})
            assert (await ws.receive_json())["code"] == "cwd_refused"
            # Cards are answered through the dispatcher: an unknown one is not
            # found, rather than interactivity being off.
            await ws.send_json({"type": "action", "conversation_id": "c1", "post_id": "p", "action_id": "a"})
            assert (await ws.receive_json())["code"] == "not_found"
        tracer = app.units[0].flow._tracer
        assert isinstance(tracer, TracerByGateway) and "ws" in tracer._by_gateway and tracer._by_gateway["ws"] is None
    finally:
        await hub.stop()
        await app.sessions.close()


def test_a_missing_receiver_secret_is_minted_into_the_env_file(tmp_path: Path) -> None:
    """A Mattermost deployment that starts without one gets a secret written to
    its own .env and a receiver built under it — buttons keep working after an
    upgrade, and the log says what to re-register."""
    settings = _settings(tmp_path)
    assert settings.integrations_secret == ""
    app = build_app(settings)
    try:
        written = Path(settings.dotenv_path).read_text()
        assert "INTEGRATIONS_SECRET=" in written
        minted = written.split("INTEGRATIONS_SECRET=")[1].splitlines()[0]
        assert len(minted) >= 16
        assert app.integrations is not None
        assert app.integrations._secret == minted
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


async def test_a_slack_only_deployment_mints_no_secret(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(
        update={"gateway": "slack", "slack_bot_token": "xoxb-x", "slack_app_token": "xapp-x"}
    )
    app = build_app(settings)
    try:
        assert not Path(settings.dotenv_path).exists()
    finally:
        for gateway in app.units[0].gateways.values():
            await gateway.stop()
        await app.sessions.close()


def test_only_the_engines_own_agent_inherits_the_whole_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """support is part of the engine and runs its CLI; a user's agent gets the
    base set plus what its profile and the deployment name."""
    monkeypatch.setenv("AGENTS_MM_TOKEN__SUPPORT", "support-token")
    app = build_app(_settings(tmp_path))
    try:
        by_name = {unit.spec.name: unit.flow._profile for unit in app.units}
        assistant, support = by_name["assistant"], by_name["support"]
        assert isinstance(assistant, PiProfile) and isinstance(support, PiProfile)
        assert assistant.inherit_all is False
        assert support.inherit_all is True
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


SHELL_AGENT_YAML = """\
name: {name}
role: helper
runtime:
  tools: [read, bash]
"""


def _two_shell_agents(tmp_path: Path) -> Settings:
    settings = _settings(tmp_path)
    root = Path(settings.agents_path) / "agents"
    for name in ("alpha", "beta"):
        (root / name).mkdir()
        (root / name / "agent.yaml").write_text(SHELL_AGENT_YAML.format(name=name), encoding="utf-8")
        (root / name / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    return settings


def test_agents_sharing_the_engines_process_with_a_shell_are_named_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Two unconfined agents with a shell in one process space can read each
    other's tool token and proofs; the engine says so by name rather than
    letting the operator find out."""
    monkeypatch.setenv("AGENTS_MM_TOKEN__ALPHA", "a")
    monkeypatch.setenv("AGENTS_MM_TOKEN__BETA", "b")
    settings = _two_shell_agents(tmp_path).model_copy(update={"runtime_confinement": "off"})
    with caplog.at_level("WARNING", logger="impi.app"):
        app = build_app(settings)
    try:
        assert "agents alpha, beta run unconfined in the engine's own process space" in caplog.text
        assert "the engine's own, support's" in caplog.text
        assert "docs/security.md" in caplog.text
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_confined_agents_are_not_named_and_an_unconfined_one_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from crucible.confinement import landlock_abi

    if not landlock_abi():
        pytest.skip("this kernel has no Landlock: every agent runs unconfined")
    monkeypatch.setenv("AGENTS_MM_TOKEN__ALPHA", "a")
    monkeypatch.setenv("AGENTS_MM_TOKEN__BETA", "b")
    monkeypatch.setenv("AGENTS_CONFINEMENT__BETA", "off")
    with caplog.at_level("INFO", logger="impi.app"):
        app = build_app(_two_shell_agents(tmp_path))
    try:
        assert "agents beta run unconfined" in caplog.text
        assert "alpha=conversation" in caplog.text and "unconfined: beta" in caplog.text
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_one_agent_alone_in_the_engine_is_nobodys_neighbour(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path)  # assistant alone, no shell either
    with caplog.at_level("WARNING", logger="impi.app"):
        app = build_app(settings)
    try:
        assert "process space" not in caplog.text
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_shared_process_agents_is_about_shells_among_neighbours() -> None:
    from impi.deployment_report import shared_process_agents

    def spec(name: str, *tools: str):
        return dataclasses.replace(
            __import__("crucible.ports.agent", fromlist=["AgentSpec"]).AgentSpec(
                name=name, display_name=name, role="r", description="", profile_dir=Path("x")
            ),
            tools=tuple(tools),
        )

    alpha, beta, gamma = spec("alpha", "bash"), spec("beta", "list_agents"), spec("gamma", "read")
    everyone_here = {"in_process": lambda name: True}
    assert shared_process_agents([alpha, beta, gamma], **everyone_here) == ("alpha", "gamma")
    assert shared_process_agents([alpha, beta], **everyone_here) == ("alpha",)
    assert shared_process_agents([beta, spec("delta", "ls")], **everyone_here) == ()
    # alone with a shell: the engine and support are still its neighbours
    assert shared_process_agents([alpha], **everyone_here) == ("alpha",)
    # moved out: a neighbour no longer
    assert shared_process_agents([alpha, gamma], in_process=lambda name: False) == ()
    # confined: the kernel keeps its neighbours' environments from it
    assert shared_process_agents([alpha, gamma], **everyone_here, confined=lambda name: name == "alpha") == ("gamma",)


def test_an_extension_that_is_present_but_not_named_is_not_loaded_and_is_named_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An extension is code in every agent's process; a directory any agent
    with `write` can add to does not get to decide what runs there."""
    settings = _settings(tmp_path).model_copy(update={"runtime_extensions": "jira, ghost"})
    root = Path(settings.agents_path) / "_extensions"
    for name in ("jira", "planted"):
        (root / name).mkdir(parents=True)
        (root / name / "index.ts").write_text("// x", encoding="utf-8")
    with caplog.at_level("WARNING", logger="impi.app"):
        paths = build_pi_extensions(settings)
    assert [Path(p).parent.name for p in paths[1:]] == ["jira"]
    assert "extension planted is present" in caplog.text and "not enabled" in caplog.text
    assert "names ghost" in caplog.text


def test_an_extension_name_that_could_walk_out_of_the_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="RUNTIME_EXTENSIONS"):
        Settings(
            _env_file=None,  # pyright: ignore[reportCallIssue]
            dotenv_path=str(tmp_path / "no-such.env"), runtime_extensions="../engine",
        )


def test_an_unwritable_env_file_does_not_stop_the_engine(tmp_path: Path) -> None:
    """A deployment configured by its environment alone (or a read-only conf/)
    starts on the bare paths, warned, rather than not at all."""
    from impi.provisioning import ensure_receiver_secret

    blocked = tmp_path / "ro"
    blocked.mkdir()
    blocked.chmod(0o500)
    try:
        settings = _settings(tmp_path).model_copy(update={"dotenv_path": str(blocked / ".env")})
        assert ensure_receiver_secret(settings, needs_receiver=True).integrations_secret == ""
    finally:
        blocked.chmod(0o700)


async def test_a_users_agent_is_confined_and_the_engines_own_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__SUPPORT", "support-token")
    app = build_app(_settings(tmp_path))
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        pi = app.runtime.driver_for("assistant")
        assert isinstance(pi, PiRuntime)
        scopes = pi._scopes
        assert isinstance(scopes, AgentProcessScopes)
        assert scopes.level_for("assistant") == "conversation"
        assert scopes.level_for("support") == "off"
        assert await scopes.scope_for("support", None) is None
        assistant = await scopes.scope_for("assistant", None)
        assert assistant is not None and any(str(p).endswith("assistant") for p in assistant.readable)
    finally:
        assert isinstance(app.sessions, SqlStore)
        await app.sessions.close()


async def test_a_conversations_process_writes_its_own_attachments_directory(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path).model_copy(update={"attachments_enabled": True})
    app = build_app(settings)
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        pi = app.runtime.driver_for("assistant")
        assert isinstance(pi, PiRuntime)
        scopes = pi._scopes
        assert isinstance(scopes, AgentProcessScopes)
        record, _ = await app.sessions.get_or_create("assistant", "dm1", "dm1", "dm")
        scope = await scopes.scope_for("assistant", record.runtime_session_id)
        assert scope is not None
        own = settings.resolved_attachments_dir / "assistant" / "dm1"
        assert own in scope.writable and scope.env["AGENT_FILES_DIR"] == str(own)
        assert settings.resolved_attachments_dir / "assistant" not in scope.writable
        # Another agent's conversation is not this agent's to write.
        theirs, _ = await app.sessions.get_or_create("other", "dm2", "dm2", "dm")
        borrowed = await scopes.scope_for("assistant", theirs.runtime_session_id)
        assert borrowed is not None and borrowed.env["AGENT_FILES_DIR"] == borrowed.env["TMPDIR"]
        # A session the inventory does not know is no conversation's.
        stranger = await scopes.scope_for("assistant", "assistant--nobody")
        assert stranger is not None and stranger.env["AGENT_FILES_DIR"] == stranger.env["TMPDIR"]
    finally:
        assert isinstance(app.sessions, SqlStore)
        await app.sessions.close()


def test_an_agent_in_a_container_of_its_own_is_told_where_its_files_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its host resolves the conversation's files directory by name, against
    this agent's files directory — so the engine has to know which one that is."""
    from crucible.runtimes.pi.hosts.remote import RemoteHost

    monkeypatch.setenv("AGENTS_HOST_TOKEN__ASSISTANT", "host-token")
    settings = _settings(tmp_path).model_copy(
        update={"attachments_enabled": True, "agent_hosts_enabled": True}
    )
    app = build_app(settings)
    try:
        assert isinstance(app.runtime, RuntimeRouter)
        pi = app.runtime.driver_for("assistant")
        assert isinstance(pi, PiRuntime)
        host = pi._hosts.for_agent("assistant")
        assert isinstance(host, RemoteHost)
        assert host._files_root == (settings.resolved_attachments_dir / "assistant").resolve()
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_a_minted_receiver_secret_is_kept_on_the_next_start(tmp_path: Path) -> None:
    """Minted once, then reused: a new one on every start would leave every
    registered slash command and every posted card dead after a restart."""
    from impi.provisioning import ensure_receiver_secret

    dotenv = tmp_path / ".env"
    settings = _settings(tmp_path).model_copy(update={"dotenv_path": str(dotenv)})
    minted = ensure_receiver_secret(settings, needs_receiver=True)
    assert minted.integrations_secret and f"INTEGRATIONS_SECRET={minted.integrations_secret}" in dotenv.read_text()
    again = ensure_receiver_secret(minted, needs_receiver=True)
    assert again is minted and dotenv.read_text().count("INTEGRATIONS_SECRET=") == 1


def test_tool_approvers_reach_the_gate(tmp_path: Path) -> None:
    from crucible.interactions.toolgate import ToolGate

    settings = _settings(tmp_path).model_copy(
        update={"integrations_secret": "k2Xy8qLmN0pRsTuVwZ", "tool_approvers": "U1, U2"}
    )
    app = build_app(settings)
    try:
        assert app.tool_runner is not None
        gate = app.tool_runner._tool_gate
        assert isinstance(gate, ToolGate) and gate._approvers == frozenset({"U1", "U2"})
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_the_grant_of_one_call_lapses_after_the_setting(tmp_path: Path, monkeypatch) -> None:
    from crucible.interactions.toolgate import ToolGate

    monkeypatch.setenv("TOOL_CALL_GRANT_TTL_S", "3600")
    app = build_app(_settings(tmp_path).model_copy(update={"integrations_secret": "k2Xy8qLmN0pRsTuVwZ"}))
    try:
        assert app.tool_runner is not None
        gate = app.tool_runner._tool_gate
        assert isinstance(gate, ToolGate) and gate._call_grant_ttl_s == 3600
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_an_image_is_inlined_up_to_the_megapixels_the_setting_names(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("INLINE_IMAGE_MAX_MEGAPIXELS", "2.5")
    app = build_app(_settings(tmp_path))
    try:
        assert app.units[0].flow._inline_image_max_pixels == 2_500_000
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_the_history_shows_of_a_message_what_the_setting_names(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HISTORY_MESSAGE_MAX_CHARS", "1200")
    app = build_app(_settings(tmp_path))
    try:
        assert app.units[0].flow._history_message_max_chars == 1200
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_the_history_holds_in_all_what_the_setting_names(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HISTORY_MAX_CHARS", "9000")
    app = build_app(_settings(tmp_path))
    try:
        flow = app.units[0].flow
        assert flow._history_max_chars == 9000 and flow._history_message_max_chars == 8000
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


@pytest.mark.parametrize("name", ["HISTORY_MESSAGE_MAX_CHARS", "HISTORY_MAX_CHARS"])
def test_the_history_limits_are_positive(tmp_path: Path, monkeypatch, name: str) -> None:
    monkeypatch.setenv(name, "0")
    with pytest.raises(ValidationError):
        _settings(tmp_path)


class _Answering:
    """The runtime build_app makes, answering each turn itself and keeping
    the prompt it was given; everything else is the real one's."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.prompts: list[str] = []

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def run_stateful(self, profile, session_id, message, *, on_event=None, cwd=None, images=(), deltas=None, as_command=False):
        self.prompts.append(message)
        return PiResult(text="ok")


def _app_answering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_yaml: str) -> tuple[App, list[_Answering]]:
    settings = _settings(tmp_path)
    (Path(settings.agents_path) / "agents" / "assistant" / "agent.yaml").write_text(AGENT_YAML + runtime_yaml, encoding="utf-8")
    built: list[_Answering] = []
    real = impi_app.build_runtime

    def answering(*args, **kwargs):
        built.append(_Answering(real(*args, **kwargs)))
        return built[-1]

    monkeypatch.setattr(impi_app, "build_runtime", answering)
    return build_app(settings), built


def _thread_turn(gateway: str, root: str) -> IncomingMessage:
    return IncomingMessage(
        ref=ConversationRef(channel_id="ch1", conversation_id=root, message_id=f"{root}-q", thread_root_id=root),
        text="what did the bot say?", user_id="u1", username="roman", kind=KIND_THREAD, mentioned=True, gateway=gateway,
    )


def test_a_cut_message_names_read_message_where_the_turn_has_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The agent has the tool; a Slack conversation of it is given only `read`.
    app, built = _app_answering(
        tmp_path, monkeypatch, "  tools: [read, read_message]\n  tools_by_gateway:\n    slack: [read]\n",
    )
    try:
        chat = FakeChat()
        for root in ("r-mm", "r-slack"):
            chat.thread_posts[root] = [PostSnippet(message_id=f"{root}-long", username="onyx", text="o" * 9000)]
        flow = app.units[0].flow
        asyncio.run(flow.handle(_thread_turn(GATEWAY_MATTERMOST, "r-mm"), chat))
        asyncio.run(flow.handle(_thread_turn(GATEWAY_SLACK, "r-slack"), chat))
        on_mattermost, on_slack = built[0].prompts
        assert '[… 1000 more characters — read_message("r-mm-long") reads it whole]' in on_mattermost
        assert "[… 1000 more characters not shown]" in on_slack and "read_message" not in on_slack
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_the_tool_server_reads_a_message_through_the_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _app_answering(tmp_path, monkeypatch, "  tools: [read_message]\n")
    try:
        assert app.tool_runner is not None
        # Wired: the reader is asked, and says it has no such conversation —
        # rather than the tool saying reading is not available here.
        answer = asyncio.run(app.tool_runner.call("assistant", "assistant--nobody", "read_message", {"message_id": "1.2"}))
        assert "could not be resolved" in answer.error
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_a_click_is_asked_of_the_very_rule_a_message_is(tmp_path: Path, monkeypatch) -> None:
    """One admission for the flows and the dispatcher: the agent's budget as
    the profile running now says it, so a click is never held to less than a
    message."""
    from crucible.budget import BudgetAdmission
    from crucible.ports.agent.spec import Budget

    app = build_app(_settings(tmp_path).model_copy(update={"integrations_secret": "k2Xy8qLmN0pRsTuVwZ"}))
    try:
        assert app.integrations is not None
        unit = app.units[0]
        admission = app.integrations._dispatcher._admission
        assert isinstance(admission, BudgetAdmission)
        assert admission is unit.flow._admission
        # The running profile's budget, read when asked: a reload swaps the spec in place.
        unit.spec = dataclasses.replace(unit.spec, budget=Budget(tokens_per_day=10))
        assert admission._budget_for("assistant") == Budget(tokens_per_day=10)
        assert admission._budget_for("nobody") == Budget()
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_the_engine_keeps_the_login_fresh(tmp_path: Path) -> None:
    from crucible.runtimes.pi.auth_refresh import AuthRefresher

    app = build_app(_settings(tmp_path))
    try:
        assert isinstance(app.auth_refresher, AuthRefresher)
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_the_deployments_fallback_models_reach_every_agents_profile(tmp_path: Path, monkeypatch) -> None:
    """The default chain and the per-agent override reach the user's agents and
    the engine's own alike, and from there the process the runtime starts."""
    from crucible.skills import SkillLibrary
    from impi.profiles import open_profile_stores

    settings = _settings(tmp_path).model_copy(update={"default_fallback_models": "other/big"})
    monkeypatch.setenv("AGENTS_FALLBACK_MODELS__SUPPORT", "local/small")
    user, engine = open_profile_stores(settings, SkillLibrary(tmp_path / "skills"))
    assert user.get("assistant").fallback_models == ("other/big",)
    assert engine.get("support").fallback_models == ("local/small",)
    app = build_app(settings)
    try:
        profile = app.units[0].flow._profile
        assert isinstance(profile, PiProfile) and profile.fallback_models == ("other/big",)
    finally:
        assert isinstance(app.sessions, SqlStore)
        asyncio.run(app.sessions.close())


def test_the_fallback_report_covers_running_agents_with_a_chain(tmp_path: Path) -> None:
    from crucible.gateways import GatewayConfig
    from crucible.ports.agent import AgentSpec
    from impi.deployment_report import fallback_report

    def spec(name: str, *chain: str) -> AgentSpec:
        return AgentSpec(name=name, display_name=name, role="r", description="", profile_dir=tmp_path,
                         fallback_models=chain)

    cfg = GatewayConfig(kind="mattermost")
    specs = [spec("a", "p/x", "q/y"), spec("b"), spec("off", "q/y"), spec("boxed", "d/z")]
    # "d" is defined here (models.json) but an agent in its own container
    # gets the credential file alone.
    line, warnings = fallback_report(
        specs, {"a": cfg, "b": cfg, "off": None, "boxed": cfg},
        providers_for=lambda name: {"p"} if name == "boxed" else {"p", "d"},
    )
    assert line == "fallback models: a: p/x → q/y; boxed: d/z"  # b names none, off does not run
    (warning,) = warnings
    assert "a → q/y" in warning and "boxed → d/z" in warning
    assert "p/x" not in warning
    assert fallback_report([spec("b")], {"b": cfg}, providers_for=lambda name: ()) == (None, [])
    # The runtime fails a silent request after its own timeout; a turn ended
    # as stalled before that never reaches the fallback models.
    _, timing = fallback_report(
        [spec("a", "p/x")], {"a": cfg}, providers_for=lambda name: {"p"},
        request_timeout_for=lambda s: 300.0,
    )
    assert len(timing) == 1 and "a (idle_timeout 120s, request 300s)" in timing[0] and "httpIdleTimeoutMs" in timing[0]
    _, never = fallback_report([spec("a", "p/x")], {"a": cfg}, providers_for=lambda name: {"p"}, request_timeout_for=lambda s: None)
    assert "request never" in never[0]
    _, fine = fallback_report([spec("a", "p/x")], {"a": cfg}, providers_for=lambda name: {"p"}, request_timeout_for=lambda s: 90.0)
    assert fine == []


async def test_an_engine_turn_for_an_http_agent_goes_through_the_hub(tmp_path: Path) -> None:
    from crucible.ports.chat.flow import TurnOutcome
    from crucible.ports.engine_turn import TurnRequest, TurnResult
    from impi.scheduling import SinkTurnDispatcher

    class Hub:
        def __init__(self) -> None:
            self.requests: list = []

        def serves(self, agent: str) -> bool:
            return agent == "web"

        async def run_turn(self, request) -> TurnResult:
            self.requests.append(request)
            return TurnResult(TurnOutcome.ACTED, text="done")

    hub = Hub()
    dispatcher = SinkTurnDispatcher({}, http=hub)  # type: ignore[arg-type]
    request = TurnRequest(agent="web", channel_id="portal:c1", conversation_id="portal:c1",
                          kind="dm", text="hi", message_id="ev-1")

    assert (await dispatcher.run_turn(request)).outcome is TurnOutcome.ACTED
    assert hub.requests == [request]


async def test_a_request_with_a_scope_of_its_own_keeps_it_on_a_chat_agent(tmp_path: Path) -> None:
    from crucible.flows.coalescer import MessageCoalescer
    from crucible.interactions import AgentSink
    from crucible.ports.chat.flow import TurnOutcome
    from crucible.ports.chat.types import EventReport
    from crucible.ports.engine_turn import TurnRequest
    from crucible.ports.turn import ENGINE_TURN_ATTRIBUTE, TurnScope
    from crucible.testing.chat import FakeChat
    from impi.scheduling import SinkTurnDispatcher

    class Answering:
        def __init__(self) -> None:
            self.batches: list = []

        async def handle_batch(self, msgs, chat) -> TurnOutcome:
            self.batches.append(msgs)
            return TurnOutcome.REPLIED

    flow = Answering()
    sinks = {"assistant": AgentSink(sink=MessageCoalescer(flow), gateways={"mattermost": FakeChat()}, default="mattermost")}
    dispatcher = SinkTurnDispatcher(sinks)

    await dispatcher.run_turn(TurnRequest(
        agent="assistant", channel_id="ch1", conversation_id="root1", kind="thread",
        text="pipeline done", message_id="ev-1", user_id="u1", username="gitlab",
        event=EventReport("gitlab", "status: success"),
        turn=TurnScope(turn_id="", attributes={"pipeline": "1234"}),
    ))
    await dispatcher.run_turn(TurnRequest(
        agent="assistant", channel_id="ch1", conversation_id="root1", kind="thread",
        text="the digest", message_id="sched-1",
    ))

    (with_scope,), (scheduled,) = flow.batches
    assert with_scope.engine_started and with_scope.event == EventReport("gitlab", "status: success")
    assert with_scope.turn is not None and with_scope.turn.attributes == {"pipeline": "1234"}
    assert with_scope.turn.turn_id == "ev-1"
    assert scheduled.turn is not None and scheduled.turn.attributes == {ENGINE_TURN_ATTRIBUTE: "1"}


def test_an_agents_gateways_are_a_list_whose_first_is_its_default(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path).model_copy(update={"gateway": "mattermost, Slack ,mattermost"})
    assert settings.gateways_for("assistant") == ("mattermost", "slack")  # order kept, repeats dropped
    assert settings.gateway_for("assistant") == "mattermost"
    monkeypatch.setenv("AGENTS_GATEWAY__ASSISTANT", "slack,http")
    assert settings.gateways_for("assistant") == ("slack", "http")
    assert settings.gateway_for("assistant") == "slack"
    assert settings.gateways_for("other") == ("mattermost", "slack")  # the global default, for the rest


def test_a_gateway_without_its_tokens_is_left_out_of_the_agents_list(tmp_path: Path) -> None:
    from impi.gateways import resolve_gateway, resolve_gateways

    settings = _settings(tmp_path).model_copy(update={"gateway": "mattermost,slack"})
    assert [c.kind for c in resolve_gateways(settings, "assistant")] == ["mattermost"]  # no Slack tokens
    both = settings.model_copy(update={"slack_bot_token": "xoxb-x", "slack_app_token": "xapp-x"})
    assert [c.kind for c in resolve_gateways(both, "assistant")] == ["mattermost", "slack"]
    default = resolve_gateway(both, "assistant")
    assert default is not None and default.kind == "mattermost"  # the default is the first
    # The library's mcp gateway is not one impi runs: an agent put on it is skipped, the rest stand.
    with_mcp = both.model_copy(update={"gateway": "mcp,slack"})
    assert [c.kind for c in resolve_gateways(with_mcp, "assistant")] == ["slack"]


async def test_build_app_reaches_one_agent_through_two_gateways(tmp_path: Path) -> None:
    """One flow, one sink, one session per conversation — and a chat client, an
    identity and a lease per gateway."""
    from crucible.gateways.slack import PROMPT_HINT, SlackGateway
    from crucible.tools.base import CAP_CHAT_ADMIN

    settings = _settings(tmp_path).model_copy(
        update={"gateway": "mattermost,slack", "slack_bot_token": "xoxb-x", "slack_app_token": "xapp-x"}
    )
    app = build_app(settings)
    try:
        unit = app.units[0]
        assert list(unit.gateways) == ["mattermost", "slack"]
        leased_mm, leased_slack = unit.gateways["mattermost"], unit.gateways["slack"]
        assert isinstance(leased_mm, LeasedGateway) and isinstance(leased_slack, LeasedGateway)
        mm, slack = leased_mm.gateway, leased_slack.gateway
        assert isinstance(mm, MattermostGateway) and isinstance(slack, SlackGateway)
        # Both gateways feed the same coalescer; a reply goes back through the
        # chat client of the gateway the message came through.
        sink = app.sinks_by_agent["assistant"]
        assert set(sink.gateways) == {"mattermost", "slack", "delegation", "trusted-delegation"} and sink.default == "mattermost"
        assert mm._sink is slack._sink
        assert sink.chat_for("slack") is slack._chat
        assert sink.chat_for("nowhere") is sink.chat  # unknown: the default's
        # The one gateway with formatting rules lends them to the agent's prompt.
        profile = unit.flow._profile
        assert isinstance(profile, PiProfile) and profile.append_system_prompt == PROMPT_HINT
        # Each gateway's capabilities are kept by its name.
        assert app.tools is not None
        assert set(app.tools.gateway_caps["assistant"]) == {"mattermost", "slack", "delegation", "trusted-delegation"}
        assert CAP_CHAT_ADMIN in app.tools.gateway_caps["assistant"]["mattermost"]
        assert set(app.tools.gateway_admins["assistant"]) == {"mattermost", "slack", "delegation", "trusted-delegation"}
        assert list(app.tools.tokens.values()).count("assistant") == 1  # one token, however many gateways
    finally:
        await _closed(app)


async def test_a_capability_one_gateway_lacks_is_still_advertised_and_checked_per_call(tmp_path: Path, monkeypatch) -> None:
    from crucible.flows.tracers import TracerByGateway
    from crucible.tools.base import CAP_CHAT_ADMIN

    monkeypatch.setenv("HTTP_CALLER_TOKEN__PORTAL", "tok-portal")
    settings = _settings(tmp_path).model_copy(update={"gateway": "mattermost,http"})
    app = build_app(settings)
    try:
        unit = app.units[0]
        assert list(unit.gateways) == ["mattermost", "http"]
        assert app.tools is not None
        caps = app.tools.gateway_caps["assistant"]
        assert CAP_CHAT_ADMIN in caps["mattermost"] and CAP_CHAT_ADMIN not in caps["http"]
        # A channel-admin tool is advertised when ANY gateway can serve it — the
        # agent's set is the union — and the server refuses it per call elsewhere.
        from crucible.tools.wiring import _gate_tools

        assert CAP_CHAT_ADMIN in app.tools.caps["assistant"]
        kept, _ = _gate_tools(engine_tool_registry(), ("create_channel",), app.tools.caps["assistant"])
        assert kept == ("create_channel",)
        _, dropped = _gate_tools(engine_tool_registry(), ("create_channel",), caps["http"])
        assert dropped == {"create_channel": frozenset({CAP_CHAT_ADMIN})}
        assert app.tools.gateway_admins["assistant"]["http"] is None  # over http there is no admin client
        assert isinstance(unit.flow._tracer, TracerByGateway)  # the journal for http turns, the widget for chat
        assert app.http_hub is not None and app.http_hub.serves("assistant")
    finally:
        await _closed(app)


async def test_an_engine_turn_goes_to_the_default_gateway_or_where_the_conversation_last_spoke(tmp_path: Path) -> None:
    """The operator's default gateway, when the conversation is live there (or
    nowhere yet); else the gateway it last spoke through — with the
    conversation's own address on that gateway."""
    from crucible.interactions import AgentSink
    from crucible.ports.chat.flow import TurnOutcome
    from crucible.ports.chat.types import KIND_THREAD
    from crucible.ports.engine_turn import TurnRequest
    from crucible.store.base import GatewayAddress
    from crucible.testing.chat import FakeChat
    from impi.scheduling import SinkTurnDispatcher

    class Recording:
        def __init__(self) -> None:
            self.turns: list[tuple[list, object]] = []

        async def handle_batch(self, msgs, chat):
            self.turns.append((msgs, chat))
            return TurnOutcome.REPLIED

    store = SqlStore(sqlite_url(tmp_path / "db.sqlite"))
    flow = Recording()
    mm, slack = FakeChat(), FakeChat()
    sinks = {"assistant": AgentSink(sink=MessageCoalescer(flow), gateways={"mattermost": mm, "slack": slack}, default="mattermost")}
    dispatcher = SinkTurnDispatcher(sinks, sessions=store)
    request = TurnRequest(agent="assistant", channel_id="ch1", conversation_id="task-7", kind="dm",
                          text="report", message_id="ev-1", user_id="u1", username="bot")
    try:
        # Nothing known yet: the default gateway, the request's own address.
        await dispatcher.run_turn(request)
        assert flow.turns[-1][1] is mm and flow.turns[-1][0][0].ref.channel_id == "ch1"
        # Live on Slack only: Slack, at the conversation's Slack address.
        await store.get_or_create("assistant", "ch1", "task-7", "dm")
        await store.set_gateway_address("assistant", "task-7", "slack", GatewayAddress("C9", "1700.1", KIND_THREAD))
        await store.get_or_create("assistant", "ch1", "task-7", "dm", gateway="slack")
        await dispatcher.run_turn(request)
        msg = flow.turns[-1][0][0]
        assert flow.turns[-1][1] is slack and (msg.ref.channel_id, msg.ref.thread_root_id) == ("C9", "1700.1")
        assert msg.gateway == "slack"  # the message says so too, for a flow that forwards it
        # Live on both: the default wins, however recently Slack spoke.
        await store.set_gateway_address("assistant", "task-7", "mattermost", GatewayAddress("ch1", "task-7", "dm"))
        await dispatcher.run_turn(request)
        assert flow.turns[-1][1] is mm and flow.turns[-1][0][0].gateway == "mattermost"
    finally:
        await store.close()


def test_a_check_of_the_mcp_servers_is_applied_to_what_the_agents_are_shown() -> None:
    from crucible.mcp import CheckReport
    from impi.app import _apply_mcp_check

    class _Tools:
        def __init__(self) -> None:
            self.calls: list[tuple[str, tuple[str, ...]]] = []

        def add_tools(self, added) -> None:
            if added:
                self.calls.append(("add", tuple(tool.name for tool in added)))

        def withdraw(self, names) -> None:
            self.calls.append(("withdraw", tuple(names)))

        def restore(self, names) -> None:
            self.calls.append(("restore", tuple(names)))

        def refresh_manifests(self) -> None:
            self.calls.append(("refresh", ()))

    tools = _Tools()
    _apply_mcp_check(tools, CheckReport(withdrawn={"a": ("mcp__a__x",)}, restored={"b": ("mcp__b__y",)}, refreshed=["c"]))  # type: ignore[arg-type]
    assert tools.calls == [("withdraw", ("mcp__a__x",)), ("restore", ("mcp__b__y",)), ("refresh", ())]
    tools = _Tools()
    _apply_mcp_check(tools, CheckReport())  # type: ignore[arg-type]
    assert tools.calls == [("withdraw", ()), ("restore", ())]  # nothing moved: no manifest rewritten
    # A tool pinned since the start joins before anything is withdrawn or rewritten.
    class _New:
        name = "mcp__c__z"

    tools = _Tools()
    _apply_mcp_check(tools, CheckReport(added={"c": (_New(),)}, refreshed=["c"]))  # type: ignore[arg-type]
    assert tools.calls == [("add", ("mcp__c__z",)), ("withdraw", ()), ("restore", ()), ("refresh", ())]
    assert Settings(_env_file=None, dotenv_path="x").mcp_recheck_s == 300.0  # pyright: ignore[reportCallIssue]


async def test_a_reload_reviews_the_mcp_servers_before_the_profiles_are_re_read() -> None:
    from crucible.mcp import CheckReport
    from impi.app import _reload

    order: list[str] = []

    class _Servers:
        async def recheck(self, names=None, *, reviewed=False):
            order.append(f"recheck reviewed={reviewed}")
            return CheckReport(restored={"a": ("mcp__a__x",)})

    class _Tools:
        def add_tools(self, added) -> None:
            pass

        def withdraw(self, names) -> None:
            order.append(f"withdraw {tuple(names)}")

        def restore(self, names) -> None:
            order.append(f"restore {tuple(names)}")

        def refresh_manifests(self) -> None:
            order.append("refresh")

    class _Reloader:
        async def reload(self, identities) -> None:
            order.append(f"profiles {sorted(identities)}")

    app = App.__new__(App)
    app.mcp_servers = _Servers()  # type: ignore[assignment]
    app.tools = _Tools()  # type: ignore[assignment]
    app.reloader = _Reloader()  # type: ignore[assignment]
    await _reload(app, {"assistant": object()})  # type: ignore[arg-type]
    assert order == ["recheck reviewed=True", "withdraw ()", "restore ('mcp__a__x',)", "profiles ['assistant']"]
    # Without servers: the profiles alone.
    order.clear()
    app.mcp_servers = None
    await _reload(app, {})
    assert order == ["profiles []"]


def test_impis_telemetry_writes_one_json_line_per_event(caplog) -> None:
    import json
    import logging

    from crucible.ports.agent import TokenUsage
    from crucible.ports.telemetry import TurnEnded
    from impi.telemetry import LogTelemetry

    event = TurnEnded(
        agent="assistant", gateway="slack", user_id="U1", conversation_id="c1", kind="thread", direct=False,
        synthetic=False, messages=1, attachments=0, outcome="replied", notice="", duration_s=1.5,
        model="openai/gpt-5.5", stop_reason="stop", tool_calls=("read",), truncated=False,
        usage=TokenUsage(input=10, output=5, total=15, cost_usd=0.0002),
    )
    with caplog.at_level(logging.INFO, logger="impi.telemetry"):
        LogTelemetry().record(event)
    (record,) = [r for r in caplog.records if r.name == "impi.telemetry"]
    line = json.loads(record.getMessage())
    assert line["event"] == "turn_ended" and line["agent"] == "assistant" and line["tool_calls"] == ["read"]
    assert line["usage"] == {"input": 10, "output": 5, "cache_read": 0, "cache_write": 0, "total": 15, "cost_usd": 0.0002}
    assert Settings(_env_file=None, dotenv_path="x").telemetry_log is True  # pyright: ignore[reportCallIssue]


def test_a_collector_named_gets_the_traces_beside_the_log(tmp_path: Path) -> None:
    """TELEMETRY_OTLP_ENDPOINT adds the trace exporter to the receivers — with
    the log when the log is on, alone when it is off — and the headers come as
    name=value pairs."""
    from crucible.ports.telemetry import Telemetries
    from crucible.telemetry_otel import OtelTelemetry

    base = _settings(tmp_path)
    settings = base.model_copy(update={
        "telemetry_otlp_endpoint": "http://phoenix:6006/v1/traces",
        "telemetry_otlp_headers": "api_key=k1, x-team = ops,broken,=novalue", "telemetry_service_name": "impi-stand",
    })
    assert settings.otlp_headers() == {"api_key": "k1", "x-team": "ops"}
    app = build_app(settings)
    assert isinstance(app.trace_exporter, OtelTelemetry) and isinstance(app.telemetry, Telemetries)
    assert app.units[0].flow._telemetry is app.telemetry  # noqa: SLF001
    exporter = app.trace_exporter._processor.span_exporter  # type: ignore[attr-defined]  # noqa: SLF001
    headers = exporter._client._headers  # noqa: SLF001
    assert exporter._endpoint == "http://phoenix:6006/v1/traces" and (headers["api_key"], headers["x-team"]) == ("k1", "ops")  # noqa: SLF001
    assert app.trace_exporter._resource.attributes["service.name"] == "impi-stand"  # noqa: SLF001
    app.trace_exporter.close()
    alone = build_app(settings.model_copy(update={"telemetry_log": False}))
    assert alone.telemetry is alone.trace_exporter and isinstance(alone.trace_exporter, OtelTelemetry)
    alone.trace_exporter.close()
    # TELEMETRY_CONTENT reaches the flow and the tool server; the default carries nothing.
    assert app.units[0].flow._telemetry_content == "none" and app.tool_runner is not None and app.tool_runner._telemetry_content == "none"  # noqa: SLF001
    telling = build_app(base.model_copy(update={"telemetry_content": "text"}))
    assert telling.units[0].flow._telemetry_content == "text" and telling.tool_runner is not None and telling.tool_runner._telemetry_content == "text"  # noqa: SLF001
    assert build_app(base).trace_exporter is None


async def test_join_running_turns_reaches_the_coalescer_and_the_http_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _settings(tmp_path)
    off = build_app(base)
    assert next(iter(off.sinks_by_agent.values())).sink._join_running_turns is False  # type: ignore[attr-defined]  # noqa: SLF001
    monkeypatch.setenv("HTTP_CALLER_TOKEN__PORTAL", "tok-portal")
    on = build_app(base.model_copy(update={"join_running_turns": True, "gateway": "http"}))
    try:
        assert next(iter(on.sinks_by_agent.values())).sink._join_running_turns is True  # type: ignore[attr-defined]  # noqa: SLF001
        assert on.http_hub is not None and on.http_hub._join_running_turns is True  # noqa: SLF001
    finally:
        await _closed(on)


def test_shared_conversation_per_author_picks_the_author_key_everywhere(tmp_path: Path) -> None:
    from crucible.ports.chat.keying import AuthorKey, PlatformKey

    base = _settings(tmp_path)
    off = build_app(base)
    sink = next(iter(off.sinks_by_agent.values())).sink
    assert isinstance(sink._keying, PlatformKey) and isinstance(off.units[0].flow._keying, PlatformKey)  # type: ignore[attr-defined]  # noqa: SLF001
    on = build_app(base.model_copy(update={"channel_conversation_per_author": True}))
    sink = next(iter(on.sinks_by_agent.values())).sink
    assert isinstance(sink._keying, AuthorKey) and isinstance(on.units[0].flow._keying, AuthorKey)  # type: ignore[attr-defined]  # noqa: SLF001


def test_impi_hands_one_telemetry_to_every_producer(tmp_path: Path) -> None:
    from impi.telemetry import LogTelemetry

    app = build_app(_settings(tmp_path))
    telemetry = app.units[0].flow._telemetry
    assert isinstance(telemetry, LogTelemetry)
    assert app.telemetry is telemetry  # the state loop reads it from here
    assert app.tool_runner is not None and app.tool_runner._telemetry is telemetry
    gate = app.tool_runner._tool_gate
    assert gate is None or getattr(gate, "_telemetry", None) is telemetry  # the gate, when confirmations are on
    assert app.mcp_servers is None or app.mcp_servers._telemetry is telemetry
    if app.scheduler is not None:
        assert app.scheduler._telemetry is telemetry


async def test_the_engines_state_is_told_on_a_timer_from_what_the_runtime_says() -> None:
    from crucible.engine_state import engine_state, tell_engine_state
    from crucible.ports.agent.runtime import RuntimeStats
    from crucible.ports.telemetry import EngineState

    class _Control:
        def stats(self) -> RuntimeStats:
            return RuntimeStats(alive=3, busy=1, capacity=8, waiting=2)

    told: list = []

    class _Telemetry:
        def record(self, event) -> None:
            told.append(event)

    assert engine_state(control=_Control(), agents=2, http_turns_active=1) == EngineState(  # type: ignore[arg-type]
        agents=2, sessions_alive=3, sessions_busy=1, capacity=8, turns_waiting=2, http_turns_active=1,
    )
    assert engine_state(control=None, agents=1, http_turns_active=0).sessions_alive == 0
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) >= 2:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        await tell_engine_state(_Telemetry(), control=_Control(), agents=lambda: 2, interval_s=30.0, sleep=sleep)  # type: ignore[arg-type]
    assert len(told) == 2 and slept == [30.0, 30.0]
    await tell_engine_state(_Telemetry(), control=None, agents=lambda: 1, interval_s=0, sleep=sleep)  # 0: told nothing, returns
    assert len(told) == 2
    assert Settings(_env_file=None, dotenv_path="x").telemetry_state_s == 60.0  # pyright: ignore[reportCallIssue]


def test_an_agent_with_tools_by_gateway_runs_its_conversations_entitled_and_the_others_do_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTS_MM_TOKEN__SCRIBE", "token-2")
    root = _agents_dir(tmp_path)
    (root / "agents" / "assistant" / "agent.yaml").write_text(
        AGENT_YAML + "  tools: [read, bash]\n  tools_by_gateway:\n    slack: [read]\n", encoding="utf-8"
    )
    (root / "agents" / "assistant" / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    other = root / "agents" / "scribe"
    other.mkdir()
    (other / "agent.yaml").write_text(AGENT_YAML.replace("assistant", "scribe") + "  tools: [read]\n", encoding="utf-8")
    (other / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        dotenv_path=str(tmp_path / "no-such.env"), agents_path=str(root), data_dir=str(tmp_path / "data"),
        mattermost_url="http://localhost:8065", mattermost_token="token",
    )
    app = build_app(settings)
    try:
        flows = {unit.flow._agent_name: unit.flow for unit in app.units}
        assert flows["assistant"]._entitlements is not None and flows["assistant"]._conversation_profiles is not None
        assert flows["scribe"]._entitlements is None  # nothing to narrow: never asked
        # A reload puts a new profile on the unit: the next turn is entitled by that one.
        msg = IncomingMessage(ref=ConversationRef("c", "c", "m"), text="hi", user_id="u1", username="u", kind="dm", gateway="slack")
        source = flows["assistant"]._entitlements
        assert asyncio.run(source.entitlement("assistant", msg)).tools == ("read",)
        unit = next(unit for unit in app.units if unit.spec.name == "assistant")
        unit.spec = dataclasses.replace(unit.spec, tools_by_gateway=(("slack", ("read", "bash")),))
        assert asyncio.run(source.entitlement("assistant", msg)).tools == ("read", "bash")
        # And what builds the conversation's profile from the entitlement reads the same one.
        assert flows["assistant"]._conversation_profiles._spec_of("assistant") is unit.spec  # type: ignore[union-attr]
    finally:
        asyncio.run(app.sessions.close())  # type: ignore[attr-defined]


def test_an_agent_with_a_channel_tool_list_alone_has_it_applied(tmp_path: Path) -> None:
    """``runtime.tools_in_channels`` with no ``tools_by_gateway`` beside it:
    a channel gets the shorter list, a direct message the agent's own."""
    root = _agents_dir(tmp_path)
    (root / "agents" / "assistant" / "agent.yaml").write_text(
        AGENT_YAML + "  tools: [read, bash]\n  tools_in_channels: [read]\n", encoding="utf-8"
    )
    (root / "agents" / "assistant" / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        dotenv_path=str(tmp_path / "no-such.env"), agents_path=str(root), data_dir=str(tmp_path / "data"),
        mattermost_url="http://localhost:8065", mattermost_token="token",
    )
    app = build_app(settings)
    try:
        source = app.units[0].flow._entitlements
        assert source is not None
        in_channel = IncomingMessage(ref=ConversationRef("c", "c", "m"), text="hi", user_id="u1", username="u", kind="channel", gateway="mattermost")
        direct = dataclasses.replace(in_channel, kind="dm")
        assert asyncio.run(source.entitlement("assistant", in_channel)).tools == ("read",)
        assert asyncio.run(source.entitlement("assistant", direct)).tools is None
    finally:
        asyncio.run(app.sessions.close())  # type: ignore[attr-defined]


def test_impis_sinks_can_stop_a_turn_and_a_gateway_map_is_honoured_with_tools_off(tmp_path: Path) -> None:
    """The sink a gateway holds in impi is the coalescer, and it stops a turn
    through its flow — the doors a person uses are live in the shipped wiring.
    A map in the profile is honoured even with the tool server off: the
    runtime's own tools are what it narrows then."""
    from crucible.ports.chat.flow import StoppableSink

    root = _agents_dir(tmp_path)
    (root / "agents" / "assistant" / "agent.yaml").write_text(
        AGENT_YAML + "  tools: [read, bash]\n  tools_by_gateway:\n    slack: [read]\n", encoding="utf-8"
    )
    (root / "agents" / "assistant" / "SYSTEM.md").write_text("You are a test agent.\n", encoding="utf-8")
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        dotenv_path=str(tmp_path / "no-such.env"), agents_path=str(root), data_dir=str(tmp_path / "data"),
        mattermost_url="http://localhost:8065", mattermost_token="token", tool_enabled=False,
    )
    app = build_app(settings)
    try:
        sink = app.sinks_by_agent["assistant"].sink
        assert isinstance(sink, StoppableSink)
        assert app.units[0].flow._entitlements is not None
    finally:
        asyncio.run(app.sessions.close())  # type: ignore[attr-defined]


def test_impi_hands_the_flow_the_conversations_received_files_for_its_captions(tmp_path: Path) -> None:
    app = build_app(_settings(tmp_path))
    try:
        assert app.units[0].flow._received_files_of is not None
    finally:
        asyncio.run(app.sessions.close())  # type: ignore[attr-defined]


def test_the_network_line_says_what_is_reached_or_why_nothing_is_restricted() -> None:
    from impi.deployment_report import network_line

    assert network_line((443, 80), abi=7) == (
        "network: a confined process connects to tcp ports 443, 80 and the services its environment points it at; binds none"
    )
    assert network_line((443, 80), abi=0) == "network: not restricted — this kernel has no Landlock"
    assert "ABI 3 has no network rules" in network_line((443, 80), abi=3)
    assert network_line((), abi=7) == "network: not restricted — RUNTIME_NETWORK_PORTS is empty"


def test_the_shared_dirs_line_names_each_directory_and_who_shares_it(tmp_path) -> None:
    from pathlib import Path

    from crucible.ports.agent import AgentSpec
    from impi.deployment_report import shared_dirs_line

    def spec(name, *shared):
        return AgentSpec(name=name, display_name=name, role="r", description="", profile_dir=tmp_path / name, shared_dirs=tuple(shared))

    assert shared_dirs_line([spec("a"), spec("b")], Path("/data/shared")) is None
    assert shared_dirs_line([spec("a", "crm-code", "docs"), spec("b", "crm-code")], Path("/data/shared")) == (
        "shared dirs under /data/shared: crm-code (a, b); docs (a)"
    )


def test_the_gvisor_lines_say_what_holds_the_processes_or_that_none_starts() -> None:
    from impi.deployment_report import (
        GVisorState,
        gvisor_confinement_line,
        gvisor_network_line,
    )

    levels = {"assistant": "conversation", "builder": "agent", "support": "off", "remote": "conversation", "loose": "off"}
    in_container = ["remote", "loose"]
    up = GVisorState(described="gVisor release 20261228, network: sandbox", refusal=None, own_network=True)
    # An agent at `off` is unconfined wherever it runs: said once, not twice.
    assert gvisor_confinement_line(levels, up, in_container, abi=7) == (
        "confinement: gVisor release 20261228, network: sandbox; assistant=conversation, builder=agent; "
        "unconfined: loose, support; in a container of its own, held by Landlock there: remote"
    )
    assert gvisor_confinement_line(levels, up, in_container, abi=0).endswith(
        "; in a container of its own, unconfined there (this kernel has no Landlock): remote"
    )
    down = GVisorState(described="gVisor", refusal="runsc (gVisor) is not installed, or not on PATH", own_network=True)
    line = gvisor_confinement_line(levels, down, in_container, abi=7)
    assert "cannot hold a process here — runsc (gVisor) is not installed" in line
    assert "no confined agent's process the engine starts will start" in line
    # The one in a container of its own still starts, and the line says so.
    assert line.endswith("; in a container of its own, held by Landlock there: remote")
    assert gvisor_network_line(up, (443, 80)) == (
        "network: a sandboxed process has a network of its own — the internet, and of this machine only "
        "these on its loopback: the services the process's environment points it at, tcp ports 443, 80 "
        "and the ports its profile names"
    )
    host = GVisorState(described="gVisor", refusal=None, own_network=False)
    assert gvisor_network_line(host, (443,)).startswith("network: not restricted — RUNTIME_GVISOR_NETWORK=host")


def test_the_state_of_gvisor_is_what_starting_a_sandbox_said(tmp_path: Path) -> None:
    from crucible.confinement import GVisor
    from impi.deployment_report import GVisorState

    state = GVisorState.of(GVisor(work_dir=tmp_path / "sandboxes", program=str(tmp_path / "no-runsc"), network="host"))
    assert state.refusal is not None and "is not installed" in state.refusal
    assert state.own_network is False and state.described == "gVisor, network: host"


def test_under_gvisor_an_agent_with_a_shell_shares_a_process_space_only_when_it_is_off() -> None:
    from crucible.ports.agent import AgentSpec
    from impi.deployment_report import GVisorState, confinement_report

    def spec(name: str) -> AgentSpec:
        return AgentSpec(name=name, display_name=name, role="r", description="", profile_dir=Path("x"), tools=("bash",))

    specs = [spec("alpha"), spec("beta")]
    configs = {"alpha": object(), "beta": object()}
    levels = {"alpha": "conversation", "beta": "off"}
    state = GVisorState(described="gVisor release 20261228, network: sandbox", refusal=None, own_network=True)
    line, warning = confinement_report(
        specs, configs, set(), level_for=levels.__getitem__, abi=0, in_process=lambda name: True, gvisor=state,  # type: ignore[arg-type]
    )
    # No Landlock on this kernel, and it does not matter: the sandbox holds alpha.
    assert "alpha=conversation" in line and "unconfined: beta" in line
    assert warning is not None and "beta" in warning and "alpha" not in warning


def test_with_gvisor_chosen_every_place_that_starts_a_process_is_given_it(tmp_path: Path, monkeypatch) -> None:
    """One mechanism, built once from the settings, reaches pi's host, every
    other runtime's driver and the tool runner: left out anywhere, processes
    there would run under Landlock while the startup line said gVisor."""
    from crucible.confinement import GVisor

    monkeypatch.setattr(GVisor, "check_available", lambda self: None)  # no runsc here: the wiring is what is asked
    settings = _settings(tmp_path).model_copy(
        update={"runtime_confinement_mechanism": "gvisor", "runtime_gvisor_bin": "/opt/gvisor/runsc"}
    )
    app = build_app(settings)
    try:
        expected = settings.confinement_mechanism()
        assert isinstance(expected, GVisor) and expected.work_dir == (tmp_path / "data" / "sandboxes").resolve()
        router = app.runtime
        drivers = router._drivers  # type: ignore[attr-defined]
        assert drivers["pi"]._hosts._default._mechanism == expected
        others = [driver for kind, driver in drivers.items() if kind != "pi"]
        assert others and all(driver._mechanism == expected for driver in others)
        assert app.tool_runner is not None and app.tool_runner._confinement_mechanism == expected
    finally:
        asyncio.run(app.sessions.close())  # type: ignore[attr-defined]


def test_person_listings_are_wired_only_where_a_server_lists_to_a_person_and_accounts_exist(tmp_path: Path) -> None:
    """Any other deployment asks nothing before a turn: no source, and the
    agents' profiles are the ones they had."""
    from crucible.mcp import (
        McpLibrary,
        McpServer,
        McpServers,
        PersonListingEntitlements,
    )
    from crucible.ports.agent import AgentSpec
    from crucible.ports.chat.keying import PlatformKey
    from impi.app import _person_listing_entitlements

    class _Accounts:
        def person_access(self, agent, msg):
            return None

    def servers(root: Path, **server) -> McpServers:
        library = McpLibrary(root / "_mcp")
        library.write(McpServer("gl", url="https://gl.example/mcp", **server))
        return McpServers(library, {})

    keying = PlatformKey()
    by_person = servers(tmp_path / "a", headers={"Authorization": "${connection:gitlab}"}, list_as="person")
    assert _person_listing_entitlements(servers(tmp_path / "b"), _Accounts(), keying) is None  # type: ignore[arg-type]
    assert _person_listing_entitlements(by_person, None, keying) is None
    make = _person_listing_entitlements(by_person, _Accounts(), keying)  # type: ignore[arg-type]
    assert make is not None
    spec = AgentSpec(name="assistant", display_name="A", role="r", description="d", profile_dir=tmp_path)
    assert isinstance(make(lambda name: spec), PersonListingEntitlements)
