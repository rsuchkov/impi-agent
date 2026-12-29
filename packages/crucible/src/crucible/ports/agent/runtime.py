# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Agent-runtime ports.

Everything outside the concrete runtime depends only on these Protocols; a
concrete driver implements them with the SAME signatures (no cast at the
composition root — the driver narrows its profile type internally at its own
boundary).

``session_id`` is chosen by the caller (SessionStore), not derived inside the
runtime: the bot's inventory and the runtime's on-disk sessions must always
agree on the key.
"""

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from crucible.ports.agent.session_control import SessionModes


@dataclass(frozen=True)
class PromptImage:
    """An image handed to the runtime as part of a turn's input.

    Images are the one kind of file a model may be able to look at directly, so
    they travel with the prompt instead of only being named in it. A runtime that
    can't take them ignores them — the prompt text names every attached file's
    path either way, so the agent can always fall back to reading the file.
    """

    data: bytes
    mime: str


@runtime_checkable
class AgentEvent(Protocol):
    """One streamed runtime event (tool started, text chunk done, ...).

    Read-only property, not a mutable attribute: concrete events are frozen
    dataclasses, and a writable protocol attribute would reject them.
    """

    @property
    def type(self) -> str: ...


EventCallback = Callable[[AgentEvent], Awaitable[None] | None]


@dataclass(frozen=True)
class Deltas:
    """What a turn asks its runtime to send as it happens, for the one watching
    it live, besides what every turn reports: the text in pieces as it is
    written (``text``, as ``TextDelta``), the model's reasoning in pieces
    (``thoughts``, as ``ThoughtDelta``), and what the runtime's built-in tools
    did (``tool_output``, as ``ToolOutput`` — the one result that ever crosses
    the port). Asked by whoever watches the turn live, and only then: asked
    nothing, a runtime sends none of it."""

    text: bool = False
    thoughts: bool = False
    tool_output: bool = False

    def __bool__(self) -> bool:
        return self.text or self.thoughts or self.tool_output


# A turn that asks for no delta — every turn nobody watches live.
NO_DELTAS = Deltas()


@dataclass(frozen=True)
class TokenUsage:
    """What a turn cost at the model, as the runtime reported it: tokens by
    kind and the runtime's own estimate of the price, in US dollars — an
    estimate from the runtime's price table, not a bill."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    total: int = 0
    cost_usd: float = 0.0

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.input + other.input, self.output + other.output, self.cache_read + other.cache_read,
            self.cache_write + other.cache_write, self.total + other.total, self.cost_usd + other.cost_usd,
        )


class AgentResult(Protocol):
    """A single turn's outcome. Flows read the final text and whether any tool
    was called; what the turn cost and who answered it are for the telemetry."""

    text: str
    # Names of the tools invoked this turn. A turn with no text but a non-empty
    # ``tool_calls`` acted deliberately — a tool that speaks to the user posts the
    # agent's message itself, so the silence after it is the answer. Flows use
    # this to tell that apart from a genuinely empty turn.
    tool_calls: list[str]
    # The model hit its length limit: ``text`` stops where the limit fell, or there is none
    # because the limit went on what came before the answer. Not an empty turn
    # — the person is told what happened rather than asked to rephrase.
    truncated: bool
    # The model that answered, as provider/model ("" when the runtime did not
    # say), how it stopped, and what it cost (None when not reported).
    model: str
    stop_reason: str | None
    usage: TokenUsage | None
    # Messages put to the turn while it ran (``RuntimeControl.join_turn``) that
    # the model never read: the run ended first. Empty for a runtime without them.
    unread: tuple[str, ...]


class AgentProfile(Protocol):
    """Opaque per-agent runtime configuration.

    A flow holds one and passes it to the runtime untouched; it never inspects
    the contents (which are runtime-specific, e.g. a config dir + model).
    """


# The variable a process reads the engine's model proxy from, when it calls
# its model through the engine with a person's own account instead of at the
# provider with the deployment's key (JSON: ``url``, the base URL to call the
# model's provider at; ``provider``, the model provider it stands in for).
# Unset for a process that calls its model itself; set through the tool
# wiring's route when the conversation's profile is built.
MODEL_PROXY_ENV = "RUNTIME_MODEL_PROXY"

# What a runtime tells the model when a turn reaches the profile's
# ``wrap_up_after``: a message in the model's own conversation, read before its
# next call, so the turn rounds off instead of being cut off. One text for every
# runtime, so an agent behaves the same whichever runs it.
WRAP_UP_NOTE = (
    "You are running out of time for this turn. Stop calling tools now and "
    "answer with what is done so far and what is left to do."
)
# The same, when it is the turn's token budget that is spent.
BUDGET_NOTE = (
    "This turn has used its token budget. Stop calling tools now and answer "
    "with what is done so far and what is left to do."
)


class AgentRuntime(Protocol):
    """Drives an agent over a conversation.

    - ``run_stateful``  — keeps memory across turns under ``session_id``. A
      ``profile`` that differs from the one the session's live process was
      started with starts a fresh process that resumes the session's memory:
      what a conversation's profile says (its tools, its system prompt
      additions) holds from its next turn, whoever changed it.
    - ``run_stateless`` — a fresh, memoryless run per call.

    ``on_event`` streams this call's runtime events (basis for status and
    streaming UX). It is bound per call, not per conversation: a later turn on
    the same session gets the callback it passed, not the first one's. Tool
    activity arrives as the neutral ``ToolStarted``/``ToolFinished`` events;
    the rest is the runtime's own vocabulary and promises only a ``type``.
    ``deltas`` says what goes to ``on_event`` as it comes beside that — the
    pieces of the turn's writing (``TextDelta``, ``ThoughtDelta``), what its
    built-in tools did (``ToolOutput``); with nothing asked, none of it does.
    ``cwd`` is the folder the process works in for the turn, a resolved path;
    with the profile's ``project_instructions`` on, the prompt says what that
    folder's own instructions are.
    ``as_command`` hands ``message`` to the runtime as its own command, to
    run as written (``reads_as_command``) — the caller's decision that a
    person typed it, on a profile that passes commands (``passes_commands``);
    without it a message reading as a command is never run as one, whatever
    the profile says. A memoryless run never hands one.
    """

    async def run_stateful(
        self,
        profile: AgentProfile,
        session_id: str,
        message: str,
        *,
        on_event: EventCallback | None = None,
        cwd: str | None = None,
        images: Sequence[PromptImage] = (),
        deltas: Deltas = NO_DELTAS,
        as_command: bool = False,
    ) -> AgentResult: ...

    async def run_stateless(
        self,
        profile: AgentProfile,
        message: str,
        *,
        on_event: EventCallback | None = None,
        images: Sequence[PromptImage] = (),
    ) -> AgentResult: ...

    def start(self) -> None:
        """Start background maintenance (idle reaping, ...). Idempotent."""
        ...

    async def close(self) -> None:
        """Release the runtime's resources (sessions, subprocesses)."""
        ...

    async def drop_agent_sessions(self, agent: str) -> int:
        """Drop an agent's idle sessions so its next turn re-initializes with the
        agent's current profile (used by hot-reload). Any in-flight turn is left
        to finish; persisted memory is unaffected — the next turn resumes it.
        Returns how many sessions were dropped."""
        ...


class TurnClock(Protocol):
    """Stops a turn's timeout while a human is being waited on.

    A turn's timeout is for a runtime that is stuck, not for a person who is
    slow: a confirmation card left on screen for two minutes must not end the
    turn — and, in a runtime that discards a timed-out session, cost the
    conversation its process. The runtime already pauses its own clock for the
    interactive requests it raises itself; this is the same pause offered to
    whoever else waits on a human on the turn's behalf — the tool server
    holding a call until its gate answers. Unknown session: a no-op, so a caller
    never has to know whether the session is live.
    """

    def human_wait(self, session_id: str) -> AbstractAsyncContextManager[None]: ...


@dataclass(frozen=True)
class RuntimeStats:
    """How full the runtime is: sessions alive (a process each), how many of
    them have a turn in flight, how many the pool admits, and how many turns are
    waiting for a slot right now."""

    alive: int
    busy: int
    capacity: int
    waiting: int


class RuntimeControl(Protocol):
    """Operating a runtime from outside its turns — what an application needs
    to manage conversations rather than merely run them.

    Kept apart from ``AgentRuntime`` so a flow depends only on running turns
    and a stand-in runtime in a test need not fake any of this.
    """

    async def has_memory(self, agent: str, session_id: str) -> bool:
        """Whether the runtime still remembers this conversation — a live
        session, its memory on disk, or the id of a session it resumes noted
        in the application's store (``SessionNotes``) — so a caller can tell
        a resumed conversation from one that starts over, without knowing
        where or how the runtime keeps it. False only when the runtime KNOWS the memory is
        gone; memory it cannot see (kept elsewhere) counts as remembered, so a
        caller may act on False without second-guessing it."""
        ...

    async def memory_updated_at(self, agent: str, session_id: str) -> datetime | None:
        """When the runtime's memory of the conversation, as this process
        reads it, last changed — its files' time, or when the id of the
        session it resumes was last noted — or None when it cannot say (no
        memory here, or memory kept out of reach). A conversation that went on
        in another process meanwhile is older here than the store knows it to
        be: the difference is what the next turn is told."""
        ...

    async def reset(self, agent: str, session_id: str) -> None:
        """Forget the conversation: end its process (freeing its slot now, not
        when the idle reaper gets to it) and delete its memory. The next turn
        under this id starts from nothing."""
        ...

    async def drop_session(self, agent: str, session_id: str) -> bool:
        """End the conversation's live process, if this runtime holds one, and
        keep its memory: the next turn starts a process that goes on from what
        the runtime remembers. What a conversation forgotten elsewhere needs —
        its memory deleted by hand, or on another replica, while a process
        here still held it — to start over rather than go on from the
        process's. A turn running on it finishes first. False when there was
        no live process."""
        ...

    async def cancel(self, session_id: str) -> bool:
        """Interrupt the turn in flight, if there is one, and keep the session
        usable: the turn ends with whatever it had, and the next one resumes
        the conversation. False when nothing was running."""
        ...

    async def join_turn(self, session_id: str, text: str) -> bool:
        """Put ``text`` to the turn in flight, for the model to read before its
        next call — a person writing into a running turn. False when nothing
        is running there, or the runtime cannot take it: the caller then
        makes a turn of it. The turn reports what the model read
        (``MessageRead``) and, when it ends, what it never got to
        (``AgentResult.unread``)."""
        ...

    def passes_commands(self, profile: AgentProfile) -> bool:
        """Whether a turn on ``profile`` hands a person's message that reads
        as the runtime's own command (``reads_as_command``) to the runtime as
        written, for it to run — the profile's ``session_control``. False for
        a runtime that has no commands of its own."""
        ...

    async def set_mode(self, agent: str, session_id: str, mode: str) -> SessionModes:
        """Put the conversation's live session in ``mode``, one the runtime
        offers there, and remember it for the conversation: a later process
        of it is put back in the mode. Returns the modes as they stand after.
        Raises ``ModeRefused``: the agent's profile hands no mode to a client
        (``session_control``), the runtime offers no such mode, no session of
        the conversation is live, or the runtime refused."""
        ...

    def stats(self) -> RuntimeStats: ...


class SessionProofs(Protocol):
    """Where a runtime gets the secret that vouches for one session.

    The runtime asks for a proof when it starts a session's process and puts
    it in that process's environment; whatever serves the process's calls
    checks the proof against the session id the call names. Revoked when the
    process goes, so a copy that outlived it buys nothing.
    """

    def issue(self, session_id: str) -> str: ...

    def revoke(self, session_id: str) -> None: ...
