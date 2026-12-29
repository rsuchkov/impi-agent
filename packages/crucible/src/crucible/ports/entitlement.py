# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What one conversation may do, as distinct from what its agent may do.

An agent's profile says which tools it has and what its system prompt is, once,
for everyone who talks to it. An application may know more about a particular
conversation: the person on the other side belongs to a group that was given
some of those tools and not others, or the conversation runs inside a system
the agent should be told about in words the model must trust. ``Entitlement``
is that knowledge in neutral terms — a subset of the agent's tool names and a
paragraph for its system prompt — and an ``EntitlementSource`` is where the
flow asks for it, with the message that opens the turn, every turn. Without a
source every conversation is entitled to the agent's whole profile, which is
how the engine has always behaved.

The flow then hands the agent's profile and the entitlement to a
``ConversationProfiles``, which builds the profile this conversation's process
runs with. What that profile looks like is the runtime's business: the neutral
``crucible.conversation_profiles`` keeps the tool server in step and asks the
runtime driver's ``ProfileNarrowing`` for the profile itself; the flow only
passes it on. The runtime restarts a conversation's process when the
profile it is handed is not the one the process was started with — its memory
is on disk, so the conversation goes on — and the tool server refuses a call
for a tool outside the conversation's set whatever the process claims.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from crucible.ports.agent.runtime import AgentProfile
from crucible.ports.chat.types import IncomingMessage
from crucible.ports.turn import CREDENTIAL_PLATFORM
from crucible.tool_manifests import MCP_SERVER_TOOLS


@dataclass(frozen=True)
class Entitlement:
    """What a conversation is allowed, out of its agent's profile.

    ``tools``: the names this conversation may use, built-ins and typed tools
    alike (the runtime's allowlist is one list) — the agent's own list is the
    ceiling, a name outside it is ignored; ``None`` leaves the agent's list as
    it is, ``()`` leaves no tool at all. ``instructions``: text the application
    vouches for, appended to the system prompt — trusted, unlike anything
    quoted in the prompt, so it must be the application's own words and never
    something a person typed. ``deferred``: names among ``tools`` the model is
    not told about until it asks — their declarations are left out of every
    request, and the runtime's own search tool loads one when the model looks
    for what it does. For a conversation with many tools and a model with a
    small window; ``None`` or empty declares everything, as always;
    ``mcp__<server>__*`` stands for the server's tools, and a name that is no
    tool of the engine's or the agent's is said in the log. Which
    tools can be deferred is the runtime's: the engine's typed tools and MCP
    tools can, a runtime's built-ins cannot, and a built-in named here is
    declared as it is. ``agents``: the names of the agents this conversation
    may hand a task to (``ask_agent``, ``delegate``) — the agent's own profile
    (``trusted_agents``, the deployment's roster) is the ceiling, a name
    outside it is ignored; ``None`` leaves the profile to decide, ``()`` lets
    the conversation ask nobody. An agent the conversation may not ask is not
    there for it: the tools list the others, and asking is answered as asking
    an agent that does not run here. For an agent of a team — its own words,
    knowledge and model, for the people of the team — to answer only them,
    whoever the asker asks for. ``model``: the ``provider/model`` this
    conversation runs on — the agent's own or one of its profile's
    ``runtime.models`` (any other is refused: the profile is the ceiling, as
    for tools); ``None`` leaves the agent's own. A model called with a
    person's connected account (``connection:<provider>``) takes the tools
    ``runtime.tools_by_credential`` allows such a conversation. ``fallback_models``:
    the models the turn moves on to when that one fails as a service fails;
    ``None`` leaves the profile's for a model on the platform's credential
    and none for one on a person's (the platform's key would pay for the
    fallback), ``()`` leaves none.
    """

    tools: Collection[str] | None = None
    instructions: str = ""
    deferred: Collection[str] | None = None
    agents: Collection[str] | None = None
    model: str | None = None
    fallback_models: Collection[str] | None = None


def shared_entitlement(entitlements: Sequence[Entitlement]) -> Entitlement:
    """What several people in one turn are jointly entitled to — a batch of
    messages in a channel or a thread may come from more than one person, and
    the turn runs once for all of them. Tools: only what every one of them
    may use (an answer of None imposes nothing; one answer of ``()`` leaves
    none). Instructions: only when every answer says the same, since words the
    application vouches for about one person cannot stand for another.
    Deferred: what any answer defers — a declaration held back for one person
    is held back for the turn, since the model that reads it is one. Agents:
    as tools — only the ones every one of them may ask. Model, and the
    fallbacks: only when every answer says the same — a model one person is
    entitled to (their own account at a provider) cannot answer for another —
    else the agent's own."""
    if not entitlements:
        return Entitlement()
    ordered = _allowed_by_all(tuple(e.tools for e in entitlements))
    agents = _allowed_by_all(tuple(e.agents for e in entitlements))
    instructions = {e.instructions for e in entitlements}
    deferred: tuple[str, ...] | None = None
    if any(e.deferred for e in entitlements):
        deferred = tuple(dict.fromkeys(name for e in entitlements for name in (e.deferred or ())))
    models = {e.model for e in entitlements}
    fallbacks = {tuple(e.fallback_models) if e.fallback_models is not None else None for e in entitlements}
    return Entitlement(
        tools=ordered,
        instructions=next(iter(instructions)) if len(instructions) == 1 else "",
        deferred=deferred,
        agents=agents,
        model=next(iter(models)) if len(models) == 1 else None,
        fallback_models=next(iter(fallbacks)) if len(fallbacks) == 1 and len(models) == 1 else None,
    )


def _allowed_by_all(answers: Sequence[Collection[str] | None]) -> Collection[str] | None:
    """The names every answer allows (an answer of None imposes nothing; one
    answer of ``()`` leaves none), in the order the first restricting answer
    gave them; None when no answer restricts. An entry that stands for a
    server's tools whole (``mcp__<server>__*``) allows each of them: against
    an answer that names some of the server's tools, those are what both
    allow — a profile's pattern met by a listing of names keeps the names."""
    allowed: tuple[str, ...] | None = None
    for names in answers:
        if names is None:
            continue
        allowed = tuple(dict.fromkeys(names)) if allowed is None else _allowed_by_both(allowed, names)
    return allowed


def _allowed_by_both(first: Sequence[str], other: Collection[str]) -> tuple[str, ...]:
    """What two answers both allow, in the first one's order; where the first
    names a server's tools whole and the other some of them, the other's names."""
    kept: list[str] = []
    # A set's order is nobody's: the tools a conversation has must come out
    # the same turn after turn, or its process is started again for nothing.
    other = other if isinstance(other, Sequence) else sorted(other)
    for entry in first:
        if entry in other:
            spelled: Sequence[str] = (entry,)
        elif MCP_SERVER_TOOLS.match(entry):
            spelled = [name for name in other if name.startswith(entry[:-1])]
        elif any(MCP_SERVER_TOOLS.match(named) and entry.startswith(named[:-1]) for named in other):
            spelled = (entry,)
        else:
            spelled = ()
        kept += [name for name in spelled if name not in kept]
    return tuple(kept)


class EntitlementSource(Protocol):
    """Where a flow asks what a conversation may do: answered from the message
    that opens the turn (who sent it, in which conversation), before the
    turn runs. The answer may differ from one turn to the next; the engine
    follows it."""

    async def entitlement(
        self, agent: str, msg: IncomingMessage, *, tools: Collection[str] | None = None
    ) -> Entitlement:
        """``tools``: the ceiling another rule already set for this conversation
        — the gateway's list, when the agent narrows one — so instructions
        that speak of tools speak of the ones that will be there. None: no
        ceiling but the agent's own."""
        ...


class ModelNotAllowed(Exception):
    """The entitlement names a model the agent's profile does not allow it to
    run — neither its own nor one of ``runtime.models``. The application's
    answer and the profile disagree; the turn does not run."""

    def __init__(self, agent: str, model: str, why: str = "") -> None:
        super().__init__(f"agent {agent!r} may not run model {model!r}" + (f": {why}" if why else ""))
        self.agent = agent
        self.model = model


@dataclass(frozen=True)
class ConversationProfile:
    """What one conversation's turn runs with: the profile for its process,
    the ``provider/model`` it runs on ("" when the agent's own is left to the
    deployment's default) and what that model is called with
    (``CREDENTIAL_*``) — the last two for the turn's record of its model
    calls."""

    profile: AgentProfile
    model: str = ""
    credential: str = CREDENTIAL_PLATFORM


class ConversationProfiles(Protocol):
    """Builds the profile a conversation's process runs with: the agent's
    profile, narrowed and extended by an entitlement, for one runtime session.
    The same inputs give the same profile, so a runtime can tell by comparing
    profiles whether the process it holds is the one this turn needs.
    ``gateway`` is the gateway the conversation is on ("" when unknown): the
    tools it cannot carry out are not offered there. Raises
    ``ModelNotAllowed`` for a model the profile does not allow."""

    def build(
        self, agent: str, profile: AgentProfile, entitlement: Entitlement, runtime_session_id: str, *, gateway: str = "",
    ) -> ConversationProfile: ...


class ProfileNarrowing(Protocol):
    """The runtime's half of building a conversation's profile: given the
    agent's profile, the tool names the conversation may use (None = all of
    the agent's), the instructions to append, the tool env the conversation's
    process gets (its manifest among it; None when tools are off) and the
    names whose declaration is deferred (None = none; exact names, a server's
    pattern already spelled out), the ``provider/model``
    the conversation runs on (None = the profile's own) and the models to
    fall back to (None = the profile's own), give back the profile for its
    process. Each runtime driver has one; the neutral
    ``crucible.conversation_profiles`` calls it and never looks inside."""

    def __call__(
        self,
        profile: AgentProfile,
        *,
        tools: Collection[str] | None,
        instructions: str,
        env: Mapping[str, str] | None,
        deferred: Collection[str] | None = None,
        model: str | None = None,
        fallback_models: Collection[str] | None = None,
    ) -> AgentProfile: ...
