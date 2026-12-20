import asyncio
import contextlib
import dataclasses
import os
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from crucible.config import TOOL_CALL_DEADLINE_S
from crucible.ports.agent.envelope import ENVELOPE_NOTE
from crucible.ports.agent.errors import AgentBusy
from crucible.ports.agent.runtime import PromptImage, RuntimeStats
from crucible.runtimes.common.limits import TurnLimits
from crucible.runtimes.common.memory import (
    forget_conversation_memory,
    migrate_session_layout,
    session_files,
)
from crucible.runtimes.common.memory import safe_session_id as _safe_session_id
from crucible.runtimes.common.pool import ManagedSession
from crucible.runtimes.pi import EXTENSION_PATH
from crucible.runtimes.pi.errors import PiProcessError
from crucible.runtimes.pi.profiles import PiProfile
from crucible.runtimes.pi.runtime import PiRuntime, SessionFactory, spawn_fingerprint
from crucible.runtimes.pi.session import PiResult, PiRpcSession


class FakeSession:
    def __init__(self, *, result: PiResult | None = None, prompt_error: Exception | None = None) -> None:
        self.steered: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.images: list[PromptImage] = []
        self.started = False
        self.closed = False
        self.busy = False
        self.usable = True
        # The real session's: the id its process proves itself under ("" =
        # none issued by this fake).
        self.proof_session_id = ""
        self.process_scope = None
        self._result = result or PiResult(text="ok")
        self._prompt_error = prompt_error
        # The listener each turn handed over — one entry per prompt, None when
        # the caller passed none, so a test can see WHICH turn got WHICH.
        self.callbacks: list[object] = []

    def start(self) -> None:
        self.started = True

    async def prompt(
        self, message: str, *, limits: TurnLimits, images: Sequence[PromptImage] = (),
        on_event: object = None, deltas: object = None,
    ) -> PiResult:
        self.calls.append(("prompt", message))
        self.images = list(images)
        self.callbacks.append(on_event)
        self.limits = limits
        if self._prompt_error is not None:
            # The real session is left unusable by a timeout or its process's
            # death — what the pool reads to drop it.
            self.usable = False
            raise self._prompt_error
        return self._result

    async def follow_up(
        self, message: str, *, limits: TurnLimits, images: Sequence[PromptImage] = (),
        on_event: object = None,
    ) -> PiResult:
        self.calls.append(("follow_up", message))
        return self._result

    async def close(self) -> None:
        self.closed = True

    def pause_clock(self):
        self.paused = True
        return contextlib.nullcontext()

    cancel_result = True

    async def cancel(self, *, timeout: float) -> bool:
        self.cancelled = True
        return self.cancel_result

    async def steer(self, text: str) -> bool:
        self.steered.append(text)
        return True


def _profile(name: str = "assistant") -> PiProfile:
    return PiProfile(name=name, config_dir=Path("agents") / name, timeout=5.0)


def _runtime_with(sessions: list[FakeSession], **kwargs) -> PiRuntime:
    created: list[FakeSession] = []

    async def factory(profile, session_id, cwd=None):
        session = sessions[len(created)]
        created.append(session)
        return session

    # FakeSession is a structural stand-in for PiRpcSession; one cast at the seam.
    rt = PiRuntime(session_factory=cast(SessionFactory, factory), **kwargs)
    rt._created = created  # type: ignore[attr-defined]
    return rt


async def test_stateful_reuses_session_with_prompt_each_turn() -> None:
    session = FakeSession()
    rt = _runtime_with([session])
    profile = _profile()

    await rt.run_stateful(profile, "assistant--T1", "first")
    await rt.run_stateful(profile, "assistant--T1", "second")

    # Every turn uses prompt (the pi session keeps history); follow_up would hang
    # an idle agent, so it must NOT be used for new turns.
    assert session.calls == [("prompt", "first"), ("prompt", "second")]
    assert len(rt._created) == 1  # type: ignore[attr-defined]


async def test_each_turn_hands_the_session_its_own_listener() -> None:
    """A conversation has many turns and each caller wants its own events. The
    listener used to bind when the session was created and stay for its life,
    so every later turn reported to whoever happened to start the first one."""
    session = FakeSession()
    rt = _runtime_with([session])
    profile = _profile()

    def first(event) -> None: ...
    def second(event) -> None: ...

    await rt.run_stateful(profile, "assistant--T1", "a", on_event=first)
    await rt.run_stateful(profile, "assistant--T1", "b", on_event=second)
    await rt.run_stateful(profile, "assistant--T1", "c")

    assert len(rt._created) == 1  # type: ignore[attr-defined]  # one session, three turns
    assert session.callbacks == [first, second, None]


async def test_stateful_different_sessions_get_different_processes() -> None:
    s1, s2 = FakeSession(), FakeSession()
    rt = _runtime_with([s1, s2])
    profile = _profile()

    await rt.run_stateful(profile, "assistant--T1", "a")
    await rt.run_stateful(profile, "assistant--T2", "b")

    assert s1.calls == [("prompt", "a")]
    assert s2.calls == [("prompt", "b")]


async def test_stateless_creates_and_closes_fresh_session() -> None:
    s1, s2 = FakeSession(), FakeSession()
    rt = _runtime_with([s1, s2])
    profile = _profile()

    await rt.run_stateless(profile, "one")
    await rt.run_stateless(profile, "two")

    assert s1.calls == [("prompt", "one")] and s1.closed
    assert s2.calls == [("prompt", "two")] and s2.closed


async def test_stateful_failure_drops_session_but_keeps_lock_object() -> None:
    bad = FakeSession(prompt_error=PiProcessError("crash"))
    good = FakeSession()
    rt = _runtime_with([bad, good])
    profile = _profile()

    with pytest.raises(PiProcessError):
        await rt.run_stateful(profile, "assistant--T1", "x")
    lock_after_drop = rt._pool._locks.get("assistant--T1")
    assert lock_after_drop is not None  # lock survives the drop...

    await rt.run_stateful(profile, "assistant--T1", "y")

    assert good.calls == [("prompt", "y")]
    assert bad.closed
    # ...and the SAME object keeps serializing the conversation afterwards:
    # a waiter queued on it and a newcomer must never hold different locks.
    assert rt._pool._locks.get("assistant--T1") is lock_after_drop


async def test_per_session_lock_serializes_turns() -> None:
    order: list[str] = []

    class SlowSession(FakeSession):
        async def prompt(
            self, message: str, *, limits: TurnLimits, images: Sequence[PromptImage] = (),
            on_event: object = None, deltas: object = None,
        ) -> PiResult:
            order.append(f"start:{message}")
            await asyncio.sleep(0.02)
            order.append(f"end:{message}")
            return PiResult(text="ok")

    session = SlowSession()
    rt = _runtime_with([session])
    profile = _profile()

    await asyncio.gather(
        rt.run_stateful(profile, "assistant--T1", "one"),
        rt.run_stateful(profile, "assistant--T1", "two"),
    )

    # No interleaving: each turn fully completes before the next starts.
    assert order in (
        ["start:one", "end:one", "start:two", "end:two"],
        ["start:two", "end:two", "start:one", "end:one"],
    )


async def test_semaphore_bounds_concurrent_sessions() -> None:
    sessions = [FakeSession() for _ in range(3)]
    rt = _runtime_with(sessions, max_concurrent_sessions=1)
    profile = _profile()

    # With a permit limit of 1, stateless runs still complete (serialized).
    await asyncio.gather(
        rt.run_stateless(profile, "a"),
        rt.run_stateless(profile, "b"),
    )
    assert all(s.closed for s in sessions[:2])


async def test_drop_agent_sessions_drops_idle_skips_busy_and_scopes_by_agent() -> None:
    a1, a2, other = FakeSession(), FakeSession(), FakeSession()
    rt = _runtime_with([a1, a2, other])

    await rt.run_stateful(_profile(), "assistant--T1", "x")
    await rt.run_stateful(_profile(), "assistant--T2", "y")
    await rt.run_stateful(_profile("developer"), "developer--T1", "z")
    a2.busy = True  # in-flight turn: the reload must leave it running

    dropped = await rt.drop_agent_sessions("assistant")

    assert dropped == 1  # only the idle assistant session
    assert a1.closed and "assistant--T1" not in rt._pool._sessions
    assert not a2.closed and "assistant--T2" in rt._pool._sessions  # busy one respawns later
    assert not other.closed and "developer--T1" in rt._pool._sessions  # other agent untouched


async def test_drop_agent_sessions_returns_zero_for_unknown_agent() -> None:
    rt = _runtime_with([FakeSession()])
    await rt.run_stateful(_profile(), "assistant--T1", "x")

    assert await rt.drop_agent_sessions("nobody") == 0
    assert "assistant--T1" in rt._pool._sessions


async def test_close_drops_all_sessions() -> None:
    s1, s2 = FakeSession(), FakeSession()
    rt = _runtime_with([s1, s2])
    profile = _profile()

    await rt.run_stateful(profile, "assistant--T1", "a")
    await rt.run_stateful(profile, "assistant--T2", "b")
    await rt.close()

    assert s1.closed and s2.closed


async def test_rejects_foreign_profile_type() -> None:
    rt = _runtime_with([FakeSession()])
    with pytest.raises(TypeError, match="PiProfile"):
        await rt.run_stateful(SimpleNamespace(), "assistant--T1", "x")  # type: ignore[arg-type]


# --- reaper ------------------------------------------------------------------


async def test_reaper_drops_idle_and_never_used_sessions_but_not_busy() -> None:
    used, never_used, busy = FakeSession(), FakeSession(), FakeSession()
    busy.busy = True
    rt = _runtime_with([used, never_used, busy], idle_ttl=10.0)
    profile = _profile()

    await rt.run_stateful(profile, "assistant--used", "x")
    # Simulate a session that was created but whose first turn never succeeded,
    # and a session stuck in a long turn.

    old = rt._pool._now() - 100.0
    rt._pool._sessions["assistant--used"].last_used = old
    rt._pool._sessions["assistant--never"] = ManagedSession(
        session=cast(PiRpcSession, never_used), agent="assistant", created_at=old
    )
    rt._pool._sessions["assistant--busy"] = ManagedSession(
        session=cast(PiRpcSession, busy), agent="assistant", created_at=old
    )
    # _reap_once releases a semaphore permit per drop; take permits for the
    # manually injected sessions so the count stays balanced.
    await rt._pool._semaphore.acquire()
    await rt._pool._semaphore.acquire()

    await rt._pool._reap_once()

    assert used.closed  # idle past TTL
    assert never_used.closed  # last_used == 0 must not mean immortal
    assert not busy.closed  # in-flight turn is never reaped
    assert "assistant--busy" in rt._pool._sessions


# --- spawn argument construction ----------------------------------------------


async def _capture_spawn(
    monkeypatch, profile, *, session_id: str | None = "assistant--T1", cwd=None, **runtime_kwargs
):
    captured: dict = {}

    async def fake_spawn(pi_bin, args, *, cwd, env=None):
        captured["args"] = args
        captured["cwd"] = cwd
        return SimpleNamespace()  # transport stub; PiRpcSession just holds it

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", fake_spawn)
    rt = PiRuntime(**runtime_kwargs)
    await rt._spawn_session(profile, session_id, cwd=cwd)
    return captured


async def test_empty_allowlist_passes_empty_tools_no_skills(monkeypatch) -> None:
    # Empty pi.tools -> --tools "" (no tools at all, confirmed vs pi); --skills
    # is always suppressed and no --skill is added when none are declared.
    profile = _profile()
    cap = await _capture_spawn(monkeypatch, profile)

    assert cap["args"][cap["args"].index("--tools") + 1] == ""  # exactly no tools
    assert "--no-builtin-tools" not in cap["args"]  # gate is --tools alone now
    assert "--no-mcp" in cap["args"]  # and no MCP server's tools slip past it
    assert "--no-skills" in cap["args"]
    assert "--skill" not in cap["args"]
    assert cap["cwd"] == str(Path("agents") / "assistant")
    # Nothing of its own: the system prompt is told about the envelope alone.
    assert cap["args"][cap["args"].index("--append-system-prompt") + 1] == ENVELOPE_NOTE


async def test_a_profile_can_leave_the_envelope_note_out(monkeypatch) -> None:
    profile = dataclasses.replace(_profile(), envelope_note=False)
    cap = await _capture_spawn(monkeypatch, profile)
    assert "--append-system-prompt" not in cap["args"]


async def test_append_system_prompt_flag(monkeypatch) -> None:
    profile = PiProfile(
        name="assistant",
        config_dir=Path("agents") / "assistant",
        timeout=5.0,
        append_system_prompt="Format as Slack mrkdwn",
    )
    cap = await _capture_spawn(monkeypatch, profile)
    i = cap["args"].index("--append-system-prompt")
    # The envelope note first, then the profile's own addition.
    assert cap["args"][i + 1] == f"{ENVELOPE_NOTE}\n\nFormat as Slack mrkdwn"


async def test_tools_allowlist_is_the_single_gate(monkeypatch) -> None:
    # read/bash (built-ins) live in the SAME allowlist as extension/typed tools.
    profile = PiProfile(
        name="assistant",
        config_dir=Path("agents") / "assistant",
        timeout=5.0,
        tools=("read", "bash", "list_agents"),
        provider="openai-codex",
        model="gpt-5.5",
        thinking="medium",
    )
    cap = await _capture_spawn(monkeypatch, profile)

    assert "--no-builtin-tools" not in cap["args"]
    assert cap["args"][cap["args"].index("--tools") + 1] == "read,bash,list_agents"
    assert cap["args"][cap["args"].index("--provider") + 1] == "openai-codex"
    assert cap["args"][cap["args"].index("--model") + 1] == "gpt-5.5"
    assert cap["args"][cap["args"].index("--thinking") + 1] == "medium"
    plain = await _capture_spawn(monkeypatch, dataclasses.replace(profile, thinking=""))
    assert "--thinking" not in plain["args"]  # unset: the runtime's own default


async def test_declared_skills_become_no_skills_plus_skill_flags(monkeypatch) -> None:
    profile = PiProfile(
        name="assistant",
        config_dir=Path("agents") / "assistant",
        timeout=5.0,
        tools=("read", "bash"),
        skills=("/abs/skills/hello", "/abs/skills/greet"),
    )
    cap = await _capture_spawn(monkeypatch, profile)

    # ambient discovery off, exactly the declared skills added
    assert "--no-skills" in cap["args"]
    skill_vals = [cap["args"][i + 1] for i, a in enumerate(cap["args"]) if a == "--skill"]
    assert skill_vals == ["/abs/skills/hello", "/abs/skills/greet"]


async def test_session_dir_is_per_agent_and_per_conversation(monkeypatch, tmp_path) -> None:
    profile = _profile()
    cap = await _capture_spawn(monkeypatch, profile, session_dir=str(tmp_path / "pi-sessions"))

    sdir = cap["args"][cap["args"].index("--session-dir") + 1]
    assert sdir == str(tmp_path / "pi-sessions" / "assistant" / "assistant--T1")
    assert Path(sdir).is_dir()  # created eagerly


async def test_a_memoryless_run_is_given_no_session_dir(monkeypatch, tmp_path) -> None:
    cap = await _capture_spawn(
        monkeypatch, _profile(), session_id=None, session_dir=str(tmp_path / "pi-sessions")
    )
    assert "--no-session" in cap["args"] and "--session-dir" not in cap["args"]
    assert not (tmp_path / "pi-sessions").exists()


async def test_session_dir_is_absolute_even_when_configured_relative(
    monkeypatch, tmp_path
) -> None:
    # pi resolves a relative --session-dir from ITS OWN cwd (the profile dir) —
    # session files would scatter into the agents dir. The runtime must resolve.
    monkeypatch.chdir(tmp_path)
    profile = _profile()
    cap = await _capture_spawn(monkeypatch, profile, session_dir="data/pi-sessions")

    sdir = Path(cap["args"][cap["args"].index("--session-dir") + 1])
    assert sdir.is_absolute()
    assert sdir == tmp_path / "data" / "pi-sessions" / "assistant" / "assistant--T1"


async def test_stateless_spawn_uses_no_session(monkeypatch) -> None:
    profile = _profile()
    cap = await _capture_spawn(monkeypatch, profile, session_id=None)

    assert "--no-session" in cap["args"]
    assert "--session-id" not in cap["args"]


def test_safe_session_id_sanitizes() -> None:
    assert _safe_session_id("assistant--abc123") == "assistant--abc123"
    # Non-ASCII input on purpose: exercises the sanitizer alphabet. A coerced
    # id carries a digest of the original, so distinct inputs stay distinct.
    assert re.fullmatch(r"1-[0-9a-f]{12}", _safe_session_id("агент/тред:1"))
    assert re.fullmatch(r"session-[0-9a-f]{12}", _safe_session_id("///"))
    assert _safe_session_id("svc:john@x") != _safe_session_id("svc:john-x")


async def test_the_session_is_told_the_coerced_id(monkeypatch) -> None:
    # The UI bridge resolves the conversation by the id the session reports;
    # the tool extension reports RUNTIME_SESSION_ID. They have to be the same.
    captured = {}

    async def fake_spawn(pi_bin, args, *, cwd, env=None):
        captured["env"] = env
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", fake_spawn)
    session = await PiRuntime()._spawn_session(_profile(), "assistant--svc:john@x")
    assert session._session_id == captured["env"]["RUNTIME_SESSION_ID"]
    assert session._session_id != "assistant--svc:john@x"


async def test_session_id_is_injected_into_env(monkeypatch) -> None:
    captured = {}

    async def fake_spawn(pi_bin, args, *, cwd, env=None):
        captured["env"] = env
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", fake_spawn)
    rt = PiRuntime()
    await rt._spawn_session(_profile(), "assistant--conv1")
    assert captured["env"]["RUNTIME_SESSION_ID"] == "assistant--conv1"


async def test_a_turn_does_not_wait_forever_for_a_free_slot() -> None:
    # Permits are held for as long as a session lives, idle included, so an
    # unbounded wait would hang the turn with no timeout to end it: the per-turn
    # deadline only starts once the session exists. (Eviction off: with it on,
    # the idle holder would simply be dropped.)
    rt = _runtime_with(
        [FakeSession(), FakeSession()], max_concurrent_sessions=1,
        evict_idle_on_pressure=False,
    )
    rt._pool._acquire_timeout = 0.05
    profile = _profile()
    await rt.run_stateful(profile, "assistant--T1", "one")  # holds the only permit

    with pytest.raises(AgentBusy, match="no runtime slot"):
        await rt.run_stateful(profile, "assistant--T2", "two")


async def test_a_freed_slot_is_taken_by_the_waiting_turn() -> None:
    rt = _runtime_with([FakeSession(), FakeSession()], max_concurrent_sessions=1)
    rt._pool._acquire_timeout = 5.0
    profile = _profile()
    await rt.run_stateful(profile, "assistant--T1", "one")
    await rt.drop_agent_sessions("assistant")  # releases the permit

    result = await rt.run_stateful(profile, "assistant--T2", "two")
    assert result.text == "ok"


async def test_human_wait_pauses_the_live_session_and_nothing_else() -> None:
    session = FakeSession()
    rt = _runtime_with([session])
    await rt.run_stateful(_profile(), "assistant--c1", "hi")

    async with rt.human_wait("assistant--c1"):
        assert session.paused is True
    # A session that is not running: a usable no-op, not an error.
    async with rt.human_wait("assistant--nobody"):
        pass


# -- making room ----------------------------------------------------------------


async def test_a_full_pool_drops_the_longest_unused_idle_session() -> None:
    first, second, third = FakeSession(), FakeSession(), FakeSession()
    rt = _runtime_with([first, second, third], max_concurrent_sessions=2)
    rt._pool._acquire_timeout = 0.05
    profile = _profile()
    await rt.run_stateful(profile, "assistant--A", "one")
    await asyncio.sleep(0.01)  # so the two have distinguishable last-used times
    await rt.run_stateful(profile, "assistant--B", "two")

    result = await rt.run_stateful(profile, "assistant--C", "three")  # no free slot

    assert result.text == "ok"
    assert first.closed and not second.closed  # A was the idlest; B stays warm
    assert set(rt._pool._sessions) == {"assistant--B", "assistant--C"}


async def test_a_session_with_a_turn_in_flight_is_never_evicted() -> None:
    busy = FakeSession()
    rt = _runtime_with([busy, FakeSession()], max_concurrent_sessions=1)
    rt._pool._acquire_timeout = 0.05
    profile = _profile()
    await rt.run_stateful(profile, "assistant--A", "one")
    busy.busy = True  # as it would be mid-prompt

    with pytest.raises(AgentBusy, match="no runtime slot"):
        await rt.run_stateful(profile, "assistant--B", "two")
    assert not busy.closed


async def test_a_session_whose_turn_is_about_to_start_is_never_evicted() -> None:
    # Between taking the conversation's lock and sending the prompt the session
    # is idle to look at; dropping it there would run the turn on a dead session.
    idle = FakeSession()
    rt = _runtime_with([idle, FakeSession()], max_concurrent_sessions=1)
    rt._pool._acquire_timeout = 0.05
    profile = _profile()
    await rt.run_stateful(profile, "assistant--A", "one")

    async with rt._pool._locks["assistant--A"]:
        with pytest.raises(AgentBusy, match="no runtime slot"):
            await rt.run_stateful(profile, "assistant--B", "two")
    assert not idle.closed


async def test_an_agents_own_bound_evicts_only_that_agents_sessions() -> None:
    mine, theirs, fresh = FakeSession(), FakeSession(), FakeSession()
    rt = _runtime_with(
        [theirs, mine, fresh], max_concurrent_sessions=4, max_sessions_per_agent=1
    )
    rt._pool._acquire_timeout = 0.05
    await rt.run_stateful(_profile("other"), "other--X", "one")  # the idlest of all
    await asyncio.sleep(0.01)
    await rt.run_stateful(_profile(), "assistant--A", "two")

    await rt.run_stateful(_profile(), "assistant--B", "three")  # assistant's bound is full

    assert mine.closed and not theirs.closed  # room came from assistant's own idle session


# -- operating the runtime from outside its turns -----------------------------


def _memory_file(root: Path, agent: str, session_id: str) -> Path:
    path = root / agent / session_id / f"2026-10-03T10-00-00_{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    return path


async def test_has_memory_sees_a_live_session_or_a_file_on_disk(tmp_path: Path) -> None:
    rt = _runtime_with([FakeSession()], session_dir=str(tmp_path))
    assert rt.has_memory("assistant", "assistant--c1") is False

    await rt.run_stateful(_profile(), "assistant--c1", "hi")
    assert rt.has_memory("assistant", "assistant--c1") is True  # live

    await rt.drop_agent_sessions("assistant")
    assert rt.has_memory("assistant", "assistant--c1") is False  # gone, and nothing on disk
    _memory_file(tmp_path, "assistant", "assistant--c1")
    assert rt.has_memory("assistant", "assistant--c1") is True  # remembered on disk
    assert rt.has_memory("other", "assistant--c1") is False  # another agent's directory


def test_forgetting_a_conversation_takes_every_file_in_its_directory_and_follows_no_link(tmp_path: Path) -> None:
    """Whichever runtime wrote them — an agent moved from one to the other
    leaves the first one's files — and a link planted there is removed, not
    followed."""
    victim = tmp_path / "victim"
    victim.write_text("kept")
    conversation = tmp_path / "assistant" / "assistant--c1"
    conversation.mkdir(parents=True)
    (conversation / "2026-01-01_assistant--c1.jsonl").write_text("{}")
    (conversation / "acp-session.json").write_text("{}")
    (conversation / "planted").symlink_to(victim)
    assert forget_conversation_memory(tmp_path, "assistant", "assistant--c1") == 3
    assert not conversation.exists() and victim.read_text() == "kept"
    assert forget_conversation_memory(tmp_path, "assistant", "assistant--c1") == 0


def test_memory_updated_at_is_the_session_files_own_time(tmp_path: Path) -> None:
    rt = _runtime_with([], session_dir=str(tmp_path))
    assert rt.memory_updated_at("assistant", "assistant--c1") is None  # nothing remembered here
    path = _memory_file(tmp_path, "assistant", "assistant--c1")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    assert rt.memory_updated_at("assistant", "assistant--c1") == datetime.fromtimestamp(
        1_700_000_000, tz=timezone.utc
    )
    assert rt.memory_updated_at("other", "assistant--c1") is None  # another agent's directory
    assert _runtime_with([]).memory_updated_at("assistant", "assistant--c1") is None  # no session dir


def test_memory_kept_side_by_side_moves_into_a_directory_per_conversation(tmp_path: Path) -> None:
    agent = tmp_path / "assistant"
    agent.mkdir()
    for name in (
        "2026-10-03T10-00-00-000Z_assistant--c1.jsonl",
        "2026-10-04T10-00-00-000Z_assistant--c1.jsonl",
        "2026-10-03T10-00-00-000Z_assistant--c2.v1.jsonl",
        "notes",  # not a memory file: left where it is
        "2026-10-03_ odd name.txt",  # not a session id after the stamp: left too
    ):
        (agent / name).write_text("{}\n")

    assert migrate_session_layout(tmp_path) == 2
    assert len(session_files(tmp_path, "assistant", "assistant--c1")) == 2
    assert len(session_files(tmp_path, "assistant", "assistant--c2.v1")) == 1
    assert (agent / "notes").is_file()
    assert sorted(p.name for p in agent.iterdir()) == [
        "2026-10-03_ odd name.txt", "assistant--c1", "assistant--c2.v1", "notes",
    ]
    assert migrate_session_layout(tmp_path) == 0  # again: nothing left to move
    assert migrate_session_layout(tmp_path / "absent") == 0


async def test_memory_the_runtime_cannot_see_counts_as_remembered(tmp_path: Path) -> None:
    """False means "start over" to the flow, which then replays the whole
    conversation; a runtime that merely cannot look must not say it."""
    from crucible.runtimes.pi.hosts import HostRouter, LocalHost

    # No session directory of its own: pi keeps the files where it likes.
    assert _runtime_with([]).has_memory("assistant", "assistant--c1") is True

    # An agent hosted elsewhere keeps its sessions in its own container.
    class Elsewhere:
        async def open(self, request):
            raise AssertionError("not spawned here")

        async def aclose(self) -> None:
            pass

    hosts = HostRouter(LocalHost(), {"remote": Elsewhere()})
    rt = _runtime_with([], session_dir=str(tmp_path), hosts=hosts)
    assert rt.has_memory("remote", "remote--c1") is True
    assert rt.has_memory("assistant", "assistant--c1") is False  # ours, and nothing there
    # ...and the memory's age is unknown for the same reasons, even with a file
    # under that name here (another agent's leftovers are not its memory).
    _memory_file(tmp_path, "remote", "remote--c1")
    assert rt.memory_updated_at("remote", "remote--c1") is None


async def test_reset_ends_the_process_frees_its_slot_and_deletes_the_memory(
    tmp_path: Path,
) -> None:
    first, second = FakeSession(), FakeSession()
    rt = _runtime_with(
        [first, second], max_concurrent_sessions=1, evict_idle_on_pressure=False,
        session_dir=str(tmp_path),
    )
    rt._pool._acquire_timeout = 0.05
    await rt.run_stateful(_profile(), "assistant--c1", "hi")
    memory = _memory_file(tmp_path, "assistant", "assistant--c1")

    await rt.reset("assistant", "assistant--c1")

    assert first.closed and not memory.exists() and not memory.parent.exists()
    assert rt.has_memory("assistant", "assistant--c1") is False
    # The slot is free right now, not when the reaper gets to it.
    assert (await rt.run_stateful(_profile(), "assistant--c2", "hi")).text == "ok"
    assert not second.closed


async def test_reset_has_the_agents_own_host_forget_what_it_keeps_and_says_when_it_cannot(tmp_path: Path) -> None:
    """An agent in a container of its own keeps its memory there: a reset asks
    its host to forget it, after the process here is ended; a host that does
    not answer is the reset's error, the memory there kept."""
    from crucible.runtimes.pi.errors import PiHostError
    from crucible.runtimes.pi.hosts import HostRouter, LocalHost

    class Container:
        def __init__(self) -> None:
            self.forgotten: list[tuple[str, str]] = []
            self.down = False

        async def open(self, request):
            raise AssertionError("not spawned here")

        async def aclose(self) -> None:
            pass

        async def kept_sessions(self, agent: str) -> frozenset[str]:
            return frozenset()

        async def forget(self, agent: str, session_id: str) -> int:
            if self.down:
                raise PiHostError(f"{agent}'s runtime host is not reachable")
            self.forgotten.append((agent, session_id))
            return 2

    container = Container()
    rt = _runtime_with([], session_dir=str(tmp_path), hosts=HostRouter(LocalHost(), {"remote": container}))
    before = _memory_file(tmp_path, "remote", "remote--c1")  # what the engine kept before it moved
    await rt.reset("remote", "remote--c1")
    assert container.forgotten == [("remote", "remote--c1")] and not before.exists()
    await rt.reset("assistant", "assistant--c1")  # an agent run here has no host to ask
    assert container.forgotten == [("remote", "remote--c1")]
    container.down = True
    with pytest.raises(PiHostError, match="not reachable"):
        await rt.reset("remote", "remote--c2")


async def test_dropping_a_session_ends_the_process_and_keeps_the_memory(tmp_path: Path) -> None:
    first, second = FakeSession(), FakeSession()
    rt = _runtime_with([first, second], max_concurrent_sessions=1, session_dir=str(tmp_path))
    await rt.run_stateful(_profile(), "assistant--c1", "hi")
    memory = _memory_file(tmp_path, "assistant", "assistant--c1")

    assert await rt.drop_session("assistant", "assistant--c1") is True
    assert first.closed and memory.exists() and rt.has_memory("assistant", "assistant--c1")
    assert await rt.drop_session("assistant", "assistant--c1") is False  # none live any more
    # The next turn is a new process, which goes on from the memory.
    assert (await rt.run_stateful(_profile(), "assistant--c1", "again")).text == "ok"
    assert not second.closed


async def test_cancel_interrupts_a_live_turn_and_drops_a_session_that_would_not_stop() -> None:
    polite, stubborn = FakeSession(), FakeSession()
    stubborn.cancel_result = False
    rt = _runtime_with([polite, stubborn], max_concurrent_sessions=2)
    await rt.run_stateful(_profile(), "assistant--a", "hi")
    await rt.run_stateful(_profile(), "assistant--b", "hi")

    assert await rt.cancel("assistant--a") is False  # idle: nothing to interrupt
    polite.busy = stubborn.busy = True
    assert await rt.cancel("assistant--a") is True
    assert polite.cancelled and not polite.closed  # the session lives on
    assert await rt.cancel("assistant--b") is True
    assert stubborn.cancelled and stubborn.closed  # it would not end its turn: dropped
    assert "assistant--b" not in rt._pool._sessions
    assert await rt.cancel("assistant--nobody") is False


async def test_steer_reaches_the_busy_session_and_nobody_else() -> None:
    busy, idle = FakeSession(), FakeSession()
    rt = _runtime_with([busy, idle], max_concurrent_sessions=2)
    await rt.run_stateful(_profile(), "assistant--a", "hi")
    await rt.run_stateful(_profile(), "assistant--b", "hi")
    assert await rt.join_turn("assistant--a", "and this") is False  # idle: no turn to put it to
    busy.busy = True
    assert await rt.join_turn("assistant--a", "and this") is True and busy.steered == ["and this"]
    assert await rt.join_turn("assistant--b", "x") is False and idle.steered == []
    assert await rt.join_turn("assistant--nobody", "x") is False  # no session at all


async def test_stats_count_what_is_alive_busy_and_waiting() -> None:
    held = FakeSession()
    rt = _runtime_with([held, FakeSession()], max_concurrent_sessions=1, evict_idle_on_pressure=False)
    rt._pool._acquire_timeout = 5.0
    assert rt.stats() == RuntimeStats(alive=0, busy=0, capacity=1, waiting=0)

    await rt.run_stateful(_profile(), "assistant--a", "hi")
    held.busy = True
    queued = asyncio.ensure_future(rt.run_stateful(_profile(), "assistant--b", "hi"))
    for _ in range(100):
        if rt.stats().waiting:
            break
        await asyncio.sleep(0.005)
    assert rt.stats() == RuntimeStats(alive=1, busy=1, capacity=1, waiting=1)

    queued.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await queued
    assert rt.stats().waiting == 0


# -- the session's own secret ---------------------------------------------------


class _Proofs:
    def __init__(self) -> None:
        self.issued: list[str] = []
        self.revoked: list[str] = []

    def issue(self, session_id: str) -> str:
        self.issued.append(session_id)
        return f"proof-for-{session_id}"

    def revoke(self, session_id: str) -> None:
        self.revoked.append(session_id)


async def test_each_process_is_handed_a_proof_for_its_own_session(monkeypatch) -> None:
    captured = {}

    async def fake_spawn(pi_bin, args, *, cwd, env=None):
        captured["env"] = env
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", fake_spawn)
    proofs = _Proofs()
    rt = PiRuntime(session_proofs=proofs)
    await rt._spawn_session(_profile(), "assistant--c1")
    assert proofs.issued == ["assistant--c1"]
    assert captured["env"]["TOOL_SESSION_PROOF"] == "proof-for-assistant--c1"

    # A memoryless run proves itself too, under a one-off id no conversation
    # resolves to — so the server can refuse a call that names no session.
    session = await rt._spawn_session(_profile(), None)
    oneshot = captured["env"]["RUNTIME_SESSION_ID"]
    assert oneshot.startswith("assistant--oneshot-") and proofs.issued == ["assistant--c1", oneshot]
    assert captured["env"]["TOOL_SESSION_PROOF"] == f"proof-for-{oneshot}"
    assert session.proof_session_id == oneshot


async def test_a_dropped_sessions_proof_is_revoked() -> None:
    proofs = _Proofs()
    rt = _runtime_with([FakeSession()], session_proofs=proofs)
    await rt.run_stateful(_profile(), "assistant--c1", "hi")
    await rt.drop_agent_sessions("assistant")
    assert proofs.revoked == ["assistant--c1"]


async def test_a_timed_out_wait_for_the_agents_own_slot_releases_nothing() -> None:
    # The agent's bound is full; waiting for it times out. The permit we never
    # took must not be handed back — that would widen the bound by one per refusal.
    held = FakeSession()
    rt = _runtime_with(
        [held, FakeSession(), FakeSession()], max_concurrent_sessions=4,
        max_sessions_per_agent=1, evict_idle_on_pressure=False,
    )
    rt._pool._acquire_timeout = 0.05
    await rt.run_stateful(_profile(), "assistant--a", "hi")
    held.busy = True
    with pytest.raises(AgentBusy):
        await rt.run_stateful(_profile(), "assistant--b", "hi")
    with pytest.raises(AgentBusy):  # still full: nothing leaked back in
        await rt.run_stateful(_profile(), "assistant--c", "hi")


async def test_the_runtime_keys_a_session_the_way_the_tool_server_sees_it() -> None:
    session = FakeSession()
    rt = _runtime_with([session])
    raw = "assistant--svc:john@x"  # a caller that did not coerce the id itself
    await rt.run_stateful(_profile(), raw, "hi")
    safe = _safe_session_id(raw)
    assert safe in rt._pool._sessions and raw not in rt._pool._sessions
    session.busy = True
    assert await rt.cancel(raw) is True  # found under either spelling
    assert rt.has_memory("assistant", safe) and rt.has_memory("assistant", raw)


async def _capture_env(monkeypatch, profile, **runtime_kwargs) -> dict:
    captured: dict = {}

    async def fake_spawn(pi_bin, args, *, cwd, env=None):
        captured["env"] = env
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.SubprocessTransport.spawn", fake_spawn)
    rt = PiRuntime(**runtime_kwargs)
    await rt._spawn_session(profile, "assistant--T1")
    return captured["env"]


async def test_every_process_runs_offline_at_startup(monkeypatch) -> None:
    """The runtime's own version check is a network call the engine does not
    want made on every spawn; a model call is not a startup call."""
    env = await _capture_env(monkeypatch, _profile())
    assert env["PI_OFFLINE"] == "1"


async def test_the_runtime_forwards_the_engines_inherited_names_and_the_profiles(monkeypatch) -> None:
    monkeypatch.setenv("BROWSER_CDP_URL", "http://browser:9222")
    monkeypatch.setenv("MYSERVICE_URL", "http://svc")
    monkeypatch.setenv("UNRELATED_TOKEN", "x")
    profile = PiProfile(name="assistant", config_dir=Path("agents") / "assistant", timeout=5.0,
                        inherit=("MYSERVICE_*",))
    env = await _capture_env(monkeypatch, profile, inherit=("BROWSER_CDP_URL",))
    assert env["BROWSER_CDP_URL"] == "http://browser:9222"
    assert env["MYSERVICE_URL"] == "http://svc"
    assert "UNRELATED_TOKEN" not in env


async def test_a_profile_that_is_part_of_the_engine_inherits_everything(monkeypatch) -> None:
    monkeypatch.setenv("UNRELATED_TOKEN", "x")
    profile = PiProfile(name="support", config_dir=Path("agents") / "support", timeout=5.0,
                        inherit_all=True)
    env = await _capture_env(monkeypatch, profile)
    assert env["UNRELATED_TOKEN"] == "x"


async def test_a_memoryless_runs_proof_dies_with_its_process() -> None:
    proofs = _Proofs()
    rt = PiRuntime(session_proofs=proofs)

    async def close() -> None:
        return None

    session = SimpleNamespace(proof_session_id="assistant--oneshot-abc123", close=close)
    await rt._pool._close(cast(PiRpcSession, session), "assistant")
    assert proofs.revoked == ["assistant--oneshot-abc123"]


async def test_the_applications_scope_reaches_the_spawn_whole(monkeypatch) -> None:
    from crucible.confinement import ProcessScope

    captured: dict = {}

    async def fake_open(self, request):
        captured["request"] = request
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.LocalHost.open", fake_open)

    class Scopes:
        async def scope_for(self, agent, session_id, *, cwd=None):
            captured["asked"] = (agent, session_id)
            return ProcessScope(writable=(Path("/x"),), env={"TMPDIR": "/x/t"})

        def release(self, agent, scope):
            captured.setdefault("released", []).append((agent, scope))

    rt = PiRuntime(scopes=Scopes())
    session = await rt._spawn_session(_profile(), "assistant--c1")
    assert captured["asked"] == ("assistant", "assistant--c1")
    assert captured["request"].process_scope.writable == (Path("/x"),)
    # Its variables name paths on one host's filesystem: the host applies them.
    assert captured["request"].process_scope.env == {"TMPDIR": "/x/t"}
    assert "TMPDIR" not in captured["request"].env
    # The process carries its scope, and hands it back when it closes.
    assert session.process_scope is captured["request"].process_scope

    async def close() -> None:
        return None

    ended = SimpleNamespace(proof_session_id="", process_scope=session.process_scope, close=close)
    await rt._pool._close(cast(PiRpcSession, ended), "assistant")
    assert captured["released"] == [("assistant", session.process_scope)]


async def test_a_process_that_never_started_hands_its_scope_back(monkeypatch) -> None:
    from crucible.confinement import ProcessScope

    async def failing_open(self, request):
        raise OSError("the runtime is not installed")

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.LocalHost.open", failing_open)
    released: list[ProcessScope] = []

    class Scopes:
        async def scope_for(self, agent, session_id, *, cwd=None):
            return ProcessScope(env={"TMPDIR": "/x/t"})

        def release(self, agent, scope):
            released.append(scope)

    rt = PiRuntime(scopes=Scopes())
    with pytest.raises(OSError):
        await rt._spawn_session(_profile(), "assistant--c1")
    assert released == [ProcessScope(env={"TMPDIR": "/x/t"})]


def test_a_runtime_left_unconfined_on_a_kernel_with_landlock_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("crucible.runtimes.pi.runtime.landlock_abi", lambda: 7)
    with caplog.at_level("WARNING", logger="crucible.runtimes.pi.runtime"):
        PiRuntime()
    assert "run unconfined although this kernel has Landlock" in caplog.text


def test_no_unconfined_warning_without_landlock_or_with_scopes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _Scopes:
        async def scope_for(self, agent: str, session_id: str | None, *, cwd: str | None = None) -> None:
            return None

        def release(self, agent: str, scope: object) -> None:
            return None

    with caplog.at_level("WARNING", logger="crucible.runtimes.pi.runtime"):
        monkeypatch.setattr("crucible.runtimes.pi.runtime.landlock_abi", lambda: 0)
        PiRuntime()
        monkeypatch.setattr("crucible.runtimes.pi.runtime.landlock_abi", lambda: 7)
        PiRuntime(scopes=_Scopes())
    assert "unconfined" not in caplog.text


async def test_a_profile_with_fallback_models_loads_the_fallback_extension_and_names_its_chain(monkeypatch) -> None:
    from crucible.runtimes.pi.runtime import (
        FALLBACK_EXTENSION_PATH,
        FALLBACK_MODELS_ENV,
    )

    captured: list = []

    async def fake_open(self, request):
        captured.append(request)
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.LocalHost.open", fake_open)
    rt = PiRuntime(extra_extensions=["/bridge/index.ts"])
    await rt._spawn_session(dataclasses.replace(_profile(), fallback_models=("a/x", "b/y")), "assistant--c1")
    await rt._spawn_session(_profile(), "assistant--c2")
    chained, plain = captured
    assert chained.env[FALLBACK_MODELS_ENV] == "a/x,b/y"
    assert chained.extensions == ("/bridge/index.ts", str(FALLBACK_EXTENSION_PATH))
    # Without a chain, neither: the process starts as it always did.
    assert FALLBACK_MODELS_ENV not in plain.env and plain.extensions == ("/bridge/index.ts",)
    assert FALLBACK_EXTENSION_PATH.is_file()


async def test_a_process_started_with_the_model_proxys_route_loads_its_extension(monkeypatch) -> None:
    from crucible.ports.agent.runtime import MODEL_PROXY_ENV
    from crucible.runtimes.pi.runtime import MODEL_PROXY_EXTENSION_PATH

    captured = []

    async def fake_open(self, request):
        captured.append(request)
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.LocalHost.open", fake_open)
    rt = PiRuntime(extra_extensions=["/bridge/index.ts"])
    routed = dataclasses.replace(_profile(), env={MODEL_PROXY_ENV: '{"url":"http://e/models/openai","provider":"openai"}'})
    await rt._spawn_session(routed, "assistant--c1")
    await rt._spawn_session(_profile(), "assistant--c2")
    with_proxy, plain = captured
    assert with_proxy.extensions == ("/bridge/index.ts", str(MODEL_PROXY_EXTENSION_PATH))
    assert plain.extensions == ("/bridge/index.ts",)
    assert MODEL_PROXY_EXTENSION_PATH.is_file()


async def test_the_chain_skips_the_profiles_own_model_and_repeats(monkeypatch) -> None:
    """Its own model in the chain would send a failed turn back where it failed:
    the extension moves past the model that failed. However the spec was made."""
    from crucible.runtimes.pi.runtime import FALLBACK_MODELS_ENV

    captured: list = []

    async def fake_open(self, request):
        captured.append(request)
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.LocalHost.open", fake_open)
    rt = PiRuntime()
    own = dataclasses.replace(_profile(), provider="p", model="m")
    await rt._spawn_session(dataclasses.replace(own, fallback_models=("b/y", "p/m", "c/z", "b/y")), "assistant--c1")
    await rt._spawn_session(dataclasses.replace(own, fallback_models=("p/m",)), "assistant--c2")
    assert captured[0].env[FALLBACK_MODELS_ENV] == "b/y,c/z"
    # Nothing left to move on to: no chain, no extension.
    assert FALLBACK_MODELS_ENV not in captured[1].env


def test_build_pi_profile_carries_the_fallback_models(tmp_path: Path) -> None:
    from crucible.ports.agent import AgentSpec
    from crucible.runtimes.pi.profiles import build_pi_profile

    spec = AgentSpec(name="a", display_name="a", role="r", description="", profile_dir=tmp_path,
                     fallback_models=("a/x",))
    assert build_pi_profile(spec).fallback_models == ("a/x",)


async def test_a_turn_with_another_profile_restarts_the_conversations_process() -> None:
    # The runtime bakes a profile in at spawn (tools, system prompt, env); a
    # turn whose profile differs gets a new process, which resumes the
    # conversation's memory from disk under the same session id.
    first, second = FakeSession(), FakeSession()
    rt = _runtime_with([first, second])
    profile = dataclasses.replace(_profile(), tools=("read", "bash"))

    await rt.run_stateful(profile, "assistant--T1", "a")
    await rt.run_stateful(dataclasses.replace(profile, tools=("read",)), "assistant--T1", "b")

    assert first.closed and first.calls == [("prompt", "a")]
    assert second.calls == [("prompt", "b")]
    assert len(rt._created) == 2  # type: ignore[attr-defined]


async def test_a_turn_in_another_directory_restarts_the_conversations_process() -> None:
    first, second = FakeSession(), FakeSession()
    rt = _runtime_with([first, second])

    await rt.run_stateful(_profile(), "assistant--T1", "a", cwd="/work/step-1")
    await rt.run_stateful(_profile(), "assistant--T1", "b", cwd="/work/step-1")
    await rt.run_stateful(_profile(), "assistant--T1", "c", cwd="/work/step-2")

    assert first.closed and [p for _, p in first.calls] == ["a", "b"]
    assert [p for _, p in second.calls] == ["c"]
    assert len(rt._created) == 2  # type: ignore[attr-defined]


async def test_what_the_runtime_reads_per_turn_does_not_restart_the_process() -> None:
    session = FakeSession()
    rt = _runtime_with([session])
    profile = _profile()

    await rt.run_stateful(profile, "assistant--T1", "a")
    await rt.run_stateful(dataclasses.replace(profile, timeout=99.0), "assistant--T1", "b")

    assert not session.closed and len(session.calls) == 2
    assert len(rt._created) == 1  # type: ignore[attr-defined]


async def test_a_restarted_process_gets_the_new_profile_and_its_own_proof() -> None:
    from crucible.runtimes.pi.runtime import spawn_fingerprint

    spawned: list[PiProfile] = []
    sessions = [FakeSession(), FakeSession()]

    async def factory(profile, session_id, cwd=None):
        spawned.append(profile)
        return sessions[len(spawned) - 1]

    rt = PiRuntime(session_factory=cast(SessionFactory, factory))
    narrow = dataclasses.replace(_profile(), append_system_prompt="Be brief.")
    await rt.run_stateful(_profile(), "assistant--T1", "a")
    await rt.run_stateful(narrow, "assistant--T1", "b")
    await rt.run_stateful(narrow, "assistant--T1", "c")

    assert spawned == [_profile(), narrow]
    assert rt._pool._sessions["assistant--T1"].fingerprint == spawn_fingerprint(narrow)
    assert spawn_fingerprint(narrow) != spawn_fingerprint(_profile())
    # A thinking level is baked in at spawn, so a change restarts the process.
    assert spawn_fingerprint(dataclasses.replace(narrow, thinking="low")) != spawn_fingerprint(narrow)
    # The digest says nothing about the env it covers.
    secret = dataclasses.replace(narrow, env={"TOOL_TOKEN": "hunter2"})
    assert "hunter2" not in spawn_fingerprint(secret)


async def test_the_turns_limits_come_from_the_profile() -> None:
    session = FakeSession()

    async def factory(profile, session_id, cwd=None):
        return session

    rt = PiRuntime(session_factory=cast(SessionFactory, factory))
    profile = dataclasses.replace(_profile(), timeout=300.0, idle_timeout=45.0, wrap_up_after=240.0, tokens_per_turn=9000)
    await rt.run_stateful(profile, "assistant--T1", "a")
    assert session.limits == TurnLimits(timeout=300.0, idle_timeout=45.0, wrap_up_after=240.0, tokens_per_turn=9000)


async def test_a_profile_with_a_loop_guard_loads_the_extension_and_hands_the_value_on(monkeypatch) -> None:
    import json

    from crucible.runtimes.pi.runtime import (
        LOOP_GUARD_ENV,
        LOOP_GUARD_EXTENSION_PATH,
        spawn_fingerprint,
    )

    captured: list = []

    async def fake_open(self, request):
        captured.append(request)
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.LocalHost.open", fake_open)
    rt = PiRuntime(extra_extensions=["/bridge/index.ts"])
    guarded = dataclasses.replace(_profile(), loop_guard={"repeat": 3, "calls": 20})
    await rt._spawn_session(guarded, "assistant--c1")
    await rt._spawn_session(_profile(), "assistant--c2")
    await rt._spawn_session(dataclasses.replace(_profile(), loop_guard=True), "assistant--c3")
    with_guard, plain, defaults = captured
    assert json.loads(with_guard.env[LOOP_GUARD_ENV]) == {"repeat": 3, "calls": 20}  # as written: the extension reads it
    assert with_guard.extensions == ("/bridge/index.ts", str(LOOP_GUARD_EXTENSION_PATH))
    assert LOOP_GUARD_ENV not in plain.env and plain.extensions == ("/bridge/index.ts",)
    assert defaults.env[LOOP_GUARD_ENV] == "true" and str(LOOP_GUARD_EXTENSION_PATH) in defaults.extensions
    # Baked into the process: a change of limits is a new process.
    assert spawn_fingerprint(guarded) != spawn_fingerprint(_profile())
    assert spawn_fingerprint(guarded) == spawn_fingerprint(dataclasses.replace(guarded))


def test_the_loop_guard_reaches_the_drivers_profile() -> None:
    from crucible.ports.agent import AgentSpec
    from crucible.runtimes.pi.profiles import build_pi_profile

    spec = AgentSpec(
        name="assistant", display_name="A", role="r", description="", profile_dir=Path("agents/assistant"),
        loop_guard={"repeat": 2, "same_result": 2, "calls": 5},
    )
    assert build_pi_profile(spec).loop_guard == {"repeat": 2, "same_result": 2, "calls": 5}
    assert build_pi_profile(dataclasses.replace(spec, loop_guard=None)).loop_guard is None


async def test_the_named_failures_go_to_the_process_beside_the_chain(monkeypatch) -> None:
    from crucible.runtimes.pi.runtime import FALLBACK_MODELS_ENV, FALLBACK_ON_ENV

    captured: list = []

    async def fake_open(self, request):
        captured.append(request)
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.LocalHost.open", fake_open)
    rt = PiRuntime()
    await rt._spawn_session(
        dataclasses.replace(_profile(), fallback_models=("a/x",), fallback_on=("no healthy deployments", "down$")), "assistant--c1",
    )
    await rt._spawn_session(dataclasses.replace(_profile(), fallback_models=("a/x",), fallback_on=()), "assistant--c2")
    await rt._spawn_session(dataclasses.replace(_profile(), fallback_on=("no healthy deployments",)), "assistant--c3")
    named, bare, no_chain = captured
    assert named.env[FALLBACK_MODELS_ENV] == "a/x" and named.env[FALLBACK_ON_ENV] == '["no healthy deployments", "down$"]'
    assert FALLBACK_ON_ENV not in bare.env  # the runtime's classifier alone
    assert FALLBACK_ON_ENV not in no_chain.env and FALLBACK_MODELS_ENV not in no_chain.env  # nothing to move on to


def test_the_runtimes_request_timeout_is_read_from_its_settings(tmp_path: Path) -> None:
    from crucible.runtimes.pi.settings import (
        DEFAULT_REQUEST_IDLE_TIMEOUT_S,
        request_idle_timeout_s,
    )

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    profile = tmp_path / "profiles" / "assistant"
    (profile / ".pi").mkdir(parents=True)
    assert request_idle_timeout_s(profile, agent_dir) == DEFAULT_REQUEST_IDLE_TIMEOUT_S  # nothing written: the runtime's own
    (agent_dir / "settings.json").write_text('{"httpIdleTimeoutMs": 90000, "cacheWarming": "off"}')
    assert request_idle_timeout_s(profile, agent_dir) == 90.0
    (profile / ".pi" / "settings.json").write_text('{"httpIdleTimeoutMs": 15000}')
    assert request_idle_timeout_s(profile, agent_dir) == 15.0  # the profile's over the global
    (profile / ".pi" / "settings.json").write_text('{"httpIdleTimeoutMs": 0}')
    assert request_idle_timeout_s(profile, agent_dir) is None  # never
    (profile / ".pi" / "settings.json").write_text('{"httpIdleTimeoutMs": "soon"}')
    assert request_idle_timeout_s(profile, agent_dir) == DEFAULT_REQUEST_IDLE_TIMEOUT_S  # refused by the runtime too
    (profile / ".pi" / "settings.json").write_text("not json")
    assert request_idle_timeout_s(profile, agent_dir) == 90.0  # unreadable: as if absent


async def test_the_personality_is_appended_to_the_runtimes_own_prompt_when_the_profile_says_so(monkeypatch) -> None:
    profile = PiProfile(
        name="assistant", config_dir=Path("agents") / "assistant", timeout=5.0,
        system_prompt_mode="append", append_system_prompt="Format as Slack mrkdwn",
    )
    cap = await _capture_spawn(monkeypatch, profile)
    args = cap["args"]
    assert "--system-prompt" not in args
    # The file first, by path, then the engine's additions as before: pi takes
    # the flag more than once and reads a path as the file's contents.
    appended = [args[i + 1] for i, flag in enumerate(args) if flag == "--append-system-prompt"]
    assert appended == [str((Path("agents") / "assistant" / "SYSTEM.md").absolute()), f"{ENVELOPE_NOTE}\n\nFormat as Slack mrkdwn"]
    assert "--no-context-files" in args
    # The mode is baked into the process: a change restarts it.
    assert spawn_fingerprint(profile) != spawn_fingerprint(dataclasses.replace(profile, system_prompt_mode="override"))


def test_the_bridge_gives_up_on_a_call_when_the_engine_says_it_does() -> None:
    # The card window is held below TOOL_CALL_DEADLINE_S on the word that the
    # bridge stops listening there; the bridge's own number has to be that one.
    source = (EXTENSION_PATH.parent / "request.ts").read_text()
    found = re.search(r"export const CALL_DEADLINE_MS = ([\d_]+);", source)
    assert found is not None
    assert int(found.group(1).replace("_", "")) == TOOL_CALL_DEADLINE_S * 1000


async def test_the_built_ins_a_person_is_asked_about_reach_the_bridge_for_the_tools_still_allowed(monkeypatch) -> None:
    from crucible.runtimes.pi.runtime import CONFIRM_ENV

    captured: list = []

    async def fake_open(self, request):
        captured.append(request)
        return SimpleNamespace()

    monkeypatch.setattr("crucible.runtimes.pi.hosts.local.LocalHost.open", fake_open)
    rt = PiRuntime(extra_extensions=["/bridge/index.ts"])
    asking = dataclasses.replace(_profile(), tools=("bash", "edit", "read"), builtins_to_confirm=("bash", "edit"))
    async with asyncio.timeout(5.0):
        await rt._spawn_session(asking, "assistant--c1")
        # Narrowed for a conversation that may not edit: only bash is asked about.
        await rt._spawn_session(dataclasses.replace(asking, tools=("bash", "read")), "assistant--c2")
        await rt._spawn_session(_profile(), "assistant--c3")
    both, narrowed, plain = captured
    assert both.env[CONFIRM_ENV] == "bash,edit" and narrowed.env[CONFIRM_ENV] == "bash"
    assert CONFIRM_ENV not in plain.env
