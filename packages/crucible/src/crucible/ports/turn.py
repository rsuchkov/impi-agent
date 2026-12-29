# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What belongs to one turn and nothing else — handed to the tools that run
inside it, and gone when it ends.

A tool is reached through a session id, which names the conversation; two turns
of the same conversation look alike from inside a tool. Some things are the
turn's, though: a credential the person sent along with this message and that
must never be stored, a request id to log against, a note the tool leaves for
whoever started the turn ("the session has expired"). ``TurnScope`` carries
them, the flow binds it to the session for the length of the turn, and a tool
reads it from its context. Secrets live in ``TurnSecrets``, which shows its
names and never its values: a scope ends up in logs and tracebacks, and the one
thing a per-turn credential must not do is outlive the turn in writing.

Where the turn answers is the turn's too: ``TurnPlace`` is the gateway the
message came through and the thread the answer goes in, bound beside the
scope, so that whatever the turn posts while it runs — a confirmation card, a
question with buttons, a file — goes where the answer goes (a direct message
answered in a thread under the person's message, say) and not merely to the
conversation's standing address.
"""

from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, NoReturn, Protocol

# The attribute a dispatcher puts on the scope of a turn the engine started
# with no scope of the application's: nobody is behind this turn, so a tool
# that would act as a person (their connected accounts, say) must not. An
# application that hands the turn a scope of its own has decided that itself.
ENGINE_TURN_ATTRIBUTE = "engine_turn"
# Present ("1") on the scope of a turn whose conversation is one person's own
# — a direct message, or a channel's conversation kept per author
# (``ConversationKey.one_persons``) — so a tool that acts as the person acts
# there as it does in a direct message. Absent where several people share
# the conversation.
ONE_PERSONS_ATTRIBUTE = "one_persons"


class TurnSecrets:
    """Named values a tool may use for this turn only. Says which names it
    holds, never what they are: ``repr``, ``str`` and pickling give nothing
    away, so a scope caught in a log line or a crash report is harmless."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values = dict(values or {})

    def get(self, name: str) -> str | None:
        return self._values.get(name)

    def names(self) -> frozenset[str]:
        return frozenset(self._values)

    def __contains__(self, name: object) -> bool:
        return name in self._values

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"TurnSecrets({sorted(self._values)})"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        raise TypeError("a turn's secrets cannot be pickled")


# What a model is called with: the deployment's own key for the provider
# (``platform``), or a person's connected account at the provider
# (``connection:<provider>``, ``crucible.ports.connections``) — the engine's
# model proxy then signs the call with the account the conversation's person
# connected, and the key never reaches the agent's process.
CREDENTIAL_PLATFORM = "platform"
CREDENTIAL_CONNECTION = "connection"


def connection_credential(provider: str) -> str:
    return f"{CREDENTIAL_CONNECTION}:{provider}"


def credential_kind(credential: str) -> str:
    """``platform`` or ``connection`` — the word ``AgentSpec.tools_by_credential`` is keyed by."""
    return credential.partition(":")[0]


def credential_provider(credential: str) -> str:
    """The provider of a ``connection:<provider>`` credential, "" for the platform's."""
    return credential.partition(":")[2]


def check_credential(value: str) -> str:
    """``value`` as a credential word: ``platform`` or ``connection:<provider>``."""
    credential = value.strip()
    if credential == CREDENTIAL_PLATFORM:
        return credential
    if credential_kind(credential) == CREDENTIAL_CONNECTION and credential_provider(credential).strip():
        return credential
    raise ValueError(f"{value!r} is not a credential: {CREDENTIAL_PLATFORM} or {CREDENTIAL_CONNECTION}:<provider>")


# What waits on a person (``Awaiting.kind``): a call the gate would have asked
# a person to confirm, or a question a tool would have put to them.
AWAITING_CONFIRMATION = "confirmation"
AWAITING_QUESTION = "question"


@dataclass(frozen=True)
class Awaiting:
    """One thing in a turn that waited on a person, as the engine saw it —
    not the model's account of it. ``tool`` is the tool's id ("" for a
    question the runtime itself would have put mid-turn, which names no
    engine tool); ``args`` the arguments the call was made with, as the
    model gave them.

    A confirmation (``AWAITING_CONFIRMATION``): ``args`` are what a one-call
    grant must match (``ToolGate.grant_call``), and ``card`` is the card the
    gate would have posted — a ``ports.chat.types.ApprovalCard``, the tool's
    preview when it has one, else the arguments — for an application to show
    the person in its own way; typed loosely here, since this leaf knows no
    chat vocabulary. A question (``AWAITING_QUESTION``): ``question`` is the
    text the asking tool was given and ``options`` its choices (empty when the
    person picks from the workspace or answers in words); the answer is the
    next message."""

    kind: str
    tool: str
    args: Mapping[str, Any] = field(default_factory=dict)
    question: str = ""
    options: tuple[str, ...] = ()
    card: object | None = None


@dataclass(frozen=True)
class TurnScope:
    """One turn's own data. ``attributes`` are plain facts a tool may read (a
    request id, a locale); ``secrets`` are values it may use and must not
    repeat; ``flags`` are notes a tool leaves for the flow that started the
    turn — codes, not prose, for the flow to act on once the turn is over;
    ``awaiting`` is what waited on a person, the same way, as data;
    ``agents`` are the agents this turn may hand a task to, when its
    conversation's entitlement names them (None: the profile decides)."""

    turn_id: str
    secrets: TurnSecrets = field(default_factory=TurnSecrets, repr=False)
    attributes: Mapping[str, str] = field(default_factory=dict)
    flags: set[str] = field(default_factory=set, compare=False)
    agents: Collection[str] | None = None
    # What the turn's model is called with (``ports.agent.spec.CREDENTIAL_*``):
    # the platform's key, or a person's connected account — the tool server
    # lets a model call through its proxy for that account alone.
    credential: str = CREDENTIAL_PLATFORM
    # Nobody waits in this turn (``TurnRequest.nobody_waits``): a program runs
    # it and reads the result, so the gate raises no card and a tool that
    # asks a person posts no question — each tells the model at once and
    # leaves an entry in ``awaiting``.
    nobody_waits: bool = False
    # What in the turn waited on a person, as the engine saw it: entries the
    # gate and the asking tools leave, read by whoever started the turn once
    # it is over.
    awaiting: list[Awaiting] = field(default_factory=list, compare=False)
    # The folder the turn works in, when its caller named one
    # (``IncomingMessage.cwd``): a tool that sends a file may send from it.
    cwd: str = ""

    def flag(self, code: str) -> None:
        """Leave a note for whoever started the turn."""
        self.flags.add(code)

    def add_awaiting(self, entry: Awaiting) -> None:
        """Leave what waits on a person for whoever started the turn."""
        self.awaiting.append(entry)


@dataclass(frozen=True)
class TurnRefused:
    """The application will not have a turn the engine wants to start run —
    the person it would act for left the group, say, or no longer proves out.
    What was to run ends with a record saying so, and the person is told in
    these words. ``final`` says whether the reason is for good: a recurring
    task refused for good is finished; refused for now (``final=False`` — a
    system did not answer the check) it skips this occurrence and keeps its
    schedule, the skips counted as failures so weeks of them pause it. A
    one-off ends either way; a turn on a task's answer has no schedule to keep."""

    text: str
    final: bool = True


@dataclass(frozen=True)
class TurnPlace:
    """Where a turn answers: the gateway its message came through and the
    thread the answer goes in — "" when it goes at the top of the channel or
    the direct message. Where the turn's own posts go while it runs."""

    gateway: str
    thread_root_id: str = ""


class TurnScopes(Protocol):
    """Where a tool's context is filled from: the scope bound to a session
    right now, or None between turns."""

    def current(self, runtime_session_id: str) -> TurnScope | None: ...


class TurnPlaces(Protocol):
    """Where the turn on a session answers right now, or None between turns."""

    def place(self, runtime_session_id: str) -> TurnPlace | None: ...


class SessionTurns(TurnScopes, TurnPlaces, Protocol):
    """The turn on a session as whoever acts on its behalf needs it: its scope,
    where it answers, and which turn it is — a scope names a turn, not which
    binding of the session it is, so ``current`` alone cannot tell a turn
    from the next one on the same session. The registry is one."""

    def turn_token(self, runtime_session_id: str) -> object | None:
        """The turn bound to the session right now, as an opaque token that
        names that turn and no later one on the same session — what a watcher
        compares to know whether the turn it saw is still the turn there.
        None between turns."""
        ...


# What a turn is told while it runs — an event for whoever shows the turn
# (``ports.agent.events``; typed loosely so this leaf knows no event, and
# whatever the sink returns is ignored — a runtime's own callback fits).
TurnEvents = Callable[[Any], object]


class TurnFeed(Protocol):
    """A way to tell the turn on a session what happened to it — the gate
    saying a call now waits on the person. Nothing is told between turns."""

    def feed(self, runtime_session_id: str, event: object) -> None: ...


class BoundTurns(TurnScopes, TurnPlaces, TurnFeed, Protocol):
    """The turns bound right now, as whoever posts for one holds them: where
    each answers, its scope, and a way to tell it what happened."""


class TurnBinding(Protocol):
    """What a flow holds: bind a turn — its scope, if the message carried one,
    where it answers, and who is told what happens to it — to a session for
    exactly that turn."""

    def bind(
        self, runtime_session_id: str, scope: TurnScope | None, *,
        place: TurnPlace | None = None, events: TurnEvents | None = None,
    ) -> AbstractAsyncContextManager[None]: ...
