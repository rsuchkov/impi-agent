# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A conversation's profile: the agent's, narrowed and extended by what the
application says the conversation may do — the neutral half.

The flow hands ``AgentFlow(..., conversation_profiles=…)`` the agent's profile,
an ``Entitlement`` (``crucible.ports.entitlement``) and the runtime session id
before every turn. ``EntitledProfiles`` keeps the engine's side in step — the
tool manifest the conversation's process advertises from and the tool server's
allowlist for this session, both from ``ToolWiring.session_env`` and both from
the one entitlement, so what the process offers and what the server runs
cannot disagree — and asks the runtime driver's ``ProfileNarrowing`` for the
profile itself, since what a profile looks like is the driver's business and
each driver ships its own.

The runtime restarts the conversation's process when the profile it is handed
differs from the one the process was started with, and resumes the
conversation's memory from disk. The default entitlement gives the agent's own
profile back, with the per-session allowlist cleared, so a conversation whose
entitlement widens again gets everything its agent has.

The other half of the same mechanism is where an entitlement comes from.
``GatewayEntitlements`` reads one off the agent's own profile —
``runtime.tools_by_gateway``, what a conversation on each gateway may use —
and joins it with an application's own source when there is one, so the
engine's rule and the application's narrow the same profile. ``McpScopeEntitlements`` is the MCP gateway's
rule: a client whose token may only read gets the agent without the tools that
would ask the person for a yes — composed in front of the application's source
as the gateway source's ``inner``.
"""

import logging
from collections.abc import Callable, Collection
from dataclasses import replace

from crucible.ports.agent.runtime import AgentProfile
from crucible.ports.agent.spec import AgentSpec, ModelOption
from crucible.ports.chat.gateway import (
    MCP_SCOPE_ACT,
    MCP_SCOPES_ATTRIBUTE,
    mcp_scopes_of,
)
from crucible.ports.chat.types import IncomingMessage
from crucible.ports.entitlement import (
    ConversationProfile,
    Entitlement,
    EntitlementSource,
    ModelNotAllowed,
    ProfileNarrowing,
    shared_entitlement,
)
from crucible.ports.turn import (
    CREDENTIAL_CONNECTION,
    CREDENTIAL_PLATFORM,
    credential_kind,
    credential_provider,
)
from crucible.tools.registry import ToolRegistry
from crucible.tools.wiring import ToolWiring, declared

logger = logging.getLogger(__name__)


class EntitledProfiles:
    """``ConversationProfiles`` over the application's ``ToolWiring`` and its
    runtime driver's ``ProfileNarrowing``."""

    def __init__(
        self, tools: ToolWiring, narrow: ProfileNarrowing, *,
        spec_of: Callable[[str], AgentSpec | None] | None = None,
    ) -> None:
        self._tools = tools
        self._narrow = narrow
        # The agent's profile, for what a conversation may run on: the models
        # it lists and the tools it keeps from a conversation on a person's
        # own account. Without it an entitlement naming a model is refused.
        self._spec_of = spec_of
        self._warned_deferred: set[tuple[str, str]] = set()  # (agent, entry) said once in the log

    def build(
        self, agent: str, profile: AgentProfile, entitlement: Entitlement, runtime_session_id: str, *, gateway: str = "",
    ) -> ConversationProfile:
        spec = self._spec_of(agent) if self._spec_of is not None else None
        option = self._model_option(agent, spec, entitlement)
        if spec is not None and (by_credential := spec.tools_with(option.credential)) is not None:
            # The tools both allow; the rest of the answer — the model among it — stays.
            entitlement = replace(entitlement, tools=shared_entitlement([entitlement, Entitlement(tools=by_credential)]).tools)
        env = self._tools.session_env(agent, runtime_session_id, entitlement.tools, gateway=gateway)
        if credential_kind(option.credential) == CREDENTIAL_CONNECTION:
            # The process calls the model through the engine, which signs the
            # call with the person's account; without the proxy the process
            # would call the provider with the deployment's key, as the
            # person's — so the model does not run at all.
            route = self._tools.model_proxy_route(credential_provider(option.credential), option.ref.partition("/")[0])
            if route is None:
                raise ModelNotAllowed(agent, option.ref, "the model proxy is off (MODEL_PROXY_ENABLED), and a person's account is called through it alone")
            env = {**(env or {}), **route}
        deferred = self._deferred(agent, spec, entitlement.deferred, runtime_session_id) if entitlement.deferred else None
        fallback: Collection[str] | None = entitlement.fallback_models
        if fallback is None and entitlement.model is not None and credential_kind(option.credential) != CREDENTIAL_PLATFORM:
            # A model on a person's account falls back to nothing by itself:
            # the profile's fallbacks run on the platform's key.
            fallback = ()
        narrowed = self._narrow(
            profile, tools=entitlement.tools, instructions=entitlement.instructions, env=env, deferred=deferred,
            model=entitlement.model, fallback_models=fallback,
        )
        return ConversationProfile(narrowed, model=option.ref, credential=option.credential)

    def _deferred(
        self, agent: str, spec: AgentSpec | None, names: Collection[str], runtime_session_id: str
    ) -> tuple[str, ...]:
        """The tools to hold back, by exact name: ``mcp__<server>__*`` stands
        for the server's tools, as in a profile. Only a tool the conversation's
        manifest advertises can be held back — the runtime's built-ins are not
        in it and are declared as they are, and a withdrawn tool or one the
        conversation may not call is not in it either; the driver is told
        nothing of a name it would only tell the model a falsehood about. A name that is no tool at all —
        not the engine's, not the agent's — is a mistake in the application's
        answer, and is said in the log, once per agent."""
        registry = self._tools.registry
        if registry is None:
            return ()
        known = set(declared(registry, spec.tools)) if spec is not None else set()
        callable_here = self._tools.conversation_tools(agent, runtime_session_id)
        held: list[str] = []
        for entry in names:
            spelled = declared(registry, (entry,))
            found = [n for n in spelled if registry.get(n) is not None]
            if not found and not set(spelled) & known and (agent, entry) not in self._warned_deferred:
                self._warned_deferred.add((agent, entry))
                logger.warning(
                    "agent %s: the entitlement defers %r, which names no tool the engine or the agent has; "
                    "nothing is held back for it", agent, entry,
                )
            held += [n for n in found if n in callable_here and n not in held]
        return tuple(held)

    @staticmethod
    def _model_option(agent: str, spec: AgentSpec | None, entitlement: Entitlement) -> ModelOption:
        if entitlement.model is None:
            return ModelOption(spec.own_model if spec is not None else "")
        option = spec.model_option(entitlement.model) if spec is not None else None
        if option is None:
            raise ModelNotAllowed(agent, entitlement.model)
        return option


class GatewayEntitlements:
    """An ``EntitlementSource`` from the agent's own profile: what
    ``runtime.tools_by_gateway`` says a conversation on the message's gateway
    may use (``AgentSpec.tools_on``), narrowed again by
    ``runtime.tools_in_channels`` where other people read the conversation — a
    channel, a thread — and nothing else: no instructions, no view of who the
    person is. Given an ``inner`` source (an application's own answer about
    the person or the place), the two are joined as several people's answers
    are: the tools both allow, the inner's instructions."""

    def __init__(self, spec_of: Callable[[str], AgentSpec | None], *, inner: EntitlementSource | None = None) -> None:
        self._spec_of = spec_of
        self._inner = inner

    async def entitlement(
        self, agent: str, msg: IncomingMessage, *, tools: Collection[str] | None = None
    ) -> Entitlement:
        spec = self._spec_of(agent)
        own = Entitlement(tools=_tools_on(spec, msg.gateway) if spec is not None else None)
        if spec is not None and spec.tools_in_channels is not None and not msg.direct:
            own = shared_entitlement([own, Entitlement(tools=spec.tools_in_channels)])
        if tools is not None:
            own = shared_entitlement([own, Entitlement(tools=tools)])
        if self._inner is None:
            return own
        # The inner source is told the ceiling the gateway sets, so instructions
        # that speak of tools speak of the ones the conversation will have.
        theirs = await self._inner.entitlement(agent, msg, tools=own.tools)
        joined = shared_entitlement([own, theirs])
        return Entitlement(
            tools=joined.tools, instructions=theirs.instructions, deferred=theirs.deferred, agents=joined.agents,
        )


class McpScopeEntitlements:
    """An ``EntitlementSource`` for the MCP gateway's read door: a turn whose
    scope carries an MCP token's scopes without ``act`` (``mcp_scopes`` — the
    client's own turn, or one it asked another agent for, which inherits
    them) is entitled to what it would have been — the ceiling it was handed,
    the ``inner`` source's answer — without every tool that would ask the
    person for a yes (``requires_confirmation``, read off the tool
    ``registry``; a server's tools spelled as a pattern are read as declared;
    a runtime's built-in is not in the registry, asks nobody, and stays). The
    door takes from what is given, never from what it is given out of: the
    ``inner`` source (the application's) is asked with the ceiling as it came,
    so an application that grants a whole set of tools at once keeps the set,
    and only its asking tools go. Any other turn is left as it is."""

    def __init__(
        self, spec_of: Callable[[str], AgentSpec | None], registry: ToolRegistry, *,
        inner: EntitlementSource | None = None,
    ) -> None:
        self._spec_of = spec_of
        self._registry = registry
        self._inner = inner

    async def entitlement(
        self, agent: str, msg: IncomingMessage, *, tools: Collection[str] | None = None
    ) -> Entitlement:
        spec = self._spec_of(agent)
        given = Entitlement(tools=tools)
        if self._inner is not None:
            theirs = await self._inner.entitlement(agent, msg, tools=tools)
            joined = shared_entitlement([given, theirs])
            given = Entitlement(
                tools=joined.tools, instructions=theirs.instructions, deferred=theirs.deferred, agents=joined.agents,
            )
        if spec is None or not _mcp_read_only(msg):
            return given
        allowed = given.tools if given.tools is not None else spec.tools
        return replace(given, tools=_asking_nobody(self._registry, tuple(allowed)))


def _mcp_read_only(msg: IncomingMessage) -> bool:
    """Whether the turn runs on an MCP token that may not act — the client's
    own turn, or one it asked another agent for, which carries the token's
    scopes on with it."""
    if msg.turn is None or MCP_SCOPES_ATTRIBUTE not in msg.turn.attributes:
        return False
    return MCP_SCOPE_ACT not in mcp_scopes_of(msg.turn.attributes)


def _asking_nobody(registry: ToolRegistry, names: tuple[str, ...]) -> tuple[str, ...]:
    """``names`` — a server's tools spelled out — without the ones that would
    ask the person for a yes."""
    kept: list[str] = []
    for name in declared(registry, names):
        tool = registry.get(name)
        if tool is None or not tool.requires_confirmation:
            kept.append(name)
    return tuple(kept)


def _tools_on(spec: AgentSpec, gateway: str) -> tuple[str, ...] | None:
    """The gateway's list; for a message that names no gateway on an agent
    that narrows some, the tools every named gateway allows — a door nobody
    named opens no wider than the narrowest one that is."""
    if gateway or not spec.tools_by_gateway:
        return spec.tools_on(gateway)
    allowed: set[str] | None = None
    for _, names in spec.tools_by_gateway:
        allowed = set(names) if allowed is None else allowed & set(names)
    first = spec.tools_by_gateway[0][1]
    return tuple(n for n in first if allowed is not None and n in allowed)
