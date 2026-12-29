# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""PiProfile: the pi-side runtime configuration of one agent.

A profile is a config dir (the agent's own directory: ``SYSTEM.md``, handed to
pi as its system prompt, and pi's own settings and permission policy under
``.pi/``) plus model/timeout/tool settings mapped onto pi CLI flags. Building profiles from ``agent.yaml`` is the
job of ``crucible.profiles`` (the ProfileStore); this module only defines the
shape the pi driver consumes.
"""

import dataclasses
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from crucible.ports.agent import AgentProfile, AgentSpec
from crucible.ports.agent.runtime import MODEL_PROXY_ENV
from crucible.ports.agent.spec import DEFAULT_IDLE_TIMEOUT_S, SYSTEM_PROMPT_OVERRIDE
from crucible.runtimes.common.narrowing import kept_tools
from crucible.runtimes.pi.builtins import is_builtin
from crucible.runtimes.pi.protocol import proxied_ref
from crucible.tool_manifests import DEFERRED_ENV, MANIFEST_ENV, MCP_SERVER_TOOLS


@dataclass(frozen=True)
class PiProfile:
    name: str
    config_dir: Path
    timeout: float
    # The single capability allowlist passed as --tools: built-in tool names
    # (read/bash/edit/write/...), extension tool names and typed tool names
    # alike. Empty = no tools at all. Naming a built-in is the only way to enable
    # it, so a coding agent lists read/bash/edit/write here.
    tools: tuple[str, ...] = ()
    # The built-ins of ``tools`` a person is asked about before each call: the
    # tool bridge blocks a call of one until the engine's card says yes.
    builtins_to_confirm: tuple[str, ...] = ()
    # Skill dirs/files (absolute) this agent gets via --skill; ambient skill
    # discovery is disabled (--no-skills), so the set is exactly these.
    skills: tuple[str, ...] = ()
    provider: str | None = None
    model: str | None = None
    # Per-agent env for this profile's pi subprocesses (merged on top of the
    # runtime's shared env). Carries per-agent secrets like the tool-server
    # token, which must NOT be shared across agents.
    env: Mapping[str, str] = field(default_factory=dict)
    # Env entries whose value is a FILE the engine wrote and the process must be
    # able to read — the tool manifest, today. Kept apart from ``env`` because a
    # path is only meaningful where it was written: a host with its own
    # filesystem is handed the content and writes its own copy.
    env_files: Mapping[str, str] = field(default_factory=dict)
    # Names (globs allowed) of the engine's environment variables this agent's
    # processes inherit beside the base set; ``inherit_all`` hands over the
    # whole environment instead — for an agent that is part of the engine.
    inherit: tuple[str, ...] = ()
    inherit_all: bool = False
    # How SYSTEM.md reaches the process: in place of pi's own system prompt
    # (``--system-prompt``, the default) or appended to it (the port's
    # ``SYSTEM_PROMPT_MODES``).
    system_prompt_mode: str = SYSTEM_PROMPT_OVERRIDE
    # Extra text appended to the agent's system prompt (--append-system-prompt),
    # e.g. gateway-specific response-formatting rules. "" = nothing appended.
    append_system_prompt: str = ""
    # Whether the system prompt also explains the envelope the flow wraps each
    # prompt in (ports/agent/envelope.py), ahead of ``append_system_prompt``.
    # Off only for a process whose prompts are not framed that way.
    envelope_note: bool = True
    # Models the process turns to, in order, when its own fails in a way the
    # runtime retries ("provider/model"); see extension/fallback.ts.
    fallback_models: tuple[str, ...] = ()
    # Failure texts (regular expressions) the process moves on for as well.
    fallback_on: tuple[str, ...] = ()
    # The runtime's thinking level (``--thinking``); "" = its default.
    thinking: str = ""
    # Read per turn like ``timeout``, so neither is part of the spawn
    # fingerprint: seconds without an event before the turn is called stalled
    # (0 = never), and active seconds after which the model is told to wrap up
    # (0 = never).
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT_S
    wrap_up_after: float = 0.0
    # Tokens a turn may spend before the model is told to round off, and a
    # quarter more before it is stopped (0 = no budget). Read per turn too.
    tokens_per_turn: int = 0
    # The loop guard as the profile wrote it (``True`` or a map of limits),
    # baked into the process as its extension's setting (extension/loopguard.ts
    # reads it); None = the extension is not loaded.
    loop_guard: bool | Mapping[str, int] | None = None
    # Whether a turn given a folder to work in is told that folder's
    # instructions (``AgentSpec.project_instructions``): their text goes after
    # ``append_system_prompt``, so a change in them restarts the process.
    project_instructions: bool = False


def build_pi_profile(spec: AgentSpec) -> PiProfile:
    """Map a neutral ``AgentSpec`` onto this driver's profile. The pi runtime
    owns its own spec->profile mapping, so the profile loader stays runtime-
    agnostic. Per-agent env (tool token/manifest) is layered on at the
    composition root, not here. A spec naming ``codemode`` raises ValueError
    (see ``CODEMODE``), and so does one asking about the calls of a tool that
    is not one of pi's built-ins (``runtime.confirm``) or one handing a client
    session modes this runtime has not (``runtime.session_control``)."""
    named = {*spec.tools, *(name for _, names in (*spec.tools_by_gateway, *spec.tools_by_credential) for name in names)}
    if CODEMODE in named:
        raise ValueError(
            f"agent {spec.name}: {CODEMODE} is not offered — a program that calls the agent's tools "
            "is the engine's run_python, which every runtime has and which keeps a program to tools that only read"
        )
    if spec.session_control:
        raise ValueError(
            f"agent {spec.name}: runtime.session_control: this runtime has no session modes or commands of its own "
            "to hand a client (leave it out, or run the agent on a runtime that has them)"
        )
    not_builtin = [name for name in spec.builtins_to_confirm if not is_builtin(name)]
    if not_builtin:
        raise ValueError(
            f"agent {spec.name}: runtime.confirm {', '.join(map(repr, not_builtin))} is not a built-in tool of this "
            "runtime: a typed tool asks by its own declaration, and only a built-in's calls are asked about here"
        )
    return PiProfile(
        name=spec.name,
        config_dir=spec.profile_dir,
        timeout=spec.timeout,
        tools=spec.tools,
        builtins_to_confirm=spec.builtins_to_confirm,
        skills=spec.skills,
        provider=spec.provider,
        model=spec.model,
        inherit=spec.inherit,
        system_prompt_mode=spec.system_prompt_mode,
        fallback_models=spec.fallback_models,
        fallback_on=spec.fallback_on,
        thinking=spec.thinking,
        idle_timeout=spec.idle_timeout,
        wrap_up_after=spec.wrap_up_after,
        tokens_per_turn=spec.budget.tokens_per_turn,
        loop_guard=spec.loop_guard,
        project_instructions=spec.project_instructions,
    )


def require_pi_profile(profile: AgentProfile) -> PiProfile:
    """Narrow the opaque port profile at the driver boundary (no cast upstream)."""
    if not isinstance(profile, PiProfile):
        raise TypeError(f"PiRuntime needs a PiProfile, got {type(profile).__name__}")
    return profile


# pi's own program tool: JavaScript that calls the session's other tools. Not
# offered — the engine's run_python does that for every runtime, and keeps a
# program to tools that only read, which pi's cannot be held to from here.
CODEMODE = "codemode"
# The runtime's own tool that loads a deferred tool for the model's next call.
TOOL_SEARCH = "tool_search"
# What the model is told of the tools it is not told about: their names, so a
# model that would not think to search knows there is something to find, and
# that a call comes after the search — one made before it is answered by the
# bridge with "not loaded yet, call again" (extension/deferred.ts).
DEFERRED_NOTE = (
    "Some tools are not declared until you load them: %s. "
    "Before calling one of them, load it: call tool_search with its exact name (or what it does); "
    "it is declared to you from your next call on."
)


def with_tool_env(profile: PiProfile, env: Mapping[str, str] | None) -> PiProfile:
    """Layer an agent's tool env (``ToolWiring.profile_env``, ``session_env``)
    onto its profile. The manifest is a PATH and goes in ``env_files``, apart
    from the rest, so a host with its own filesystem is handed the content
    instead of a path that means nothing there. None leaves the profile as it
    is: there are no typed tools."""
    if env is None:
        return profile
    values = dict(env)
    manifest = values.pop(MANIFEST_ENV, "")
    return dataclasses.replace(
        profile,
        env=values,
        env_files={MANIFEST_ENV: manifest} if manifest else {},
    )


def _held_tools(tools: tuple[str, ...], deferred: tuple[str, ...]) -> tuple[str, ...]:
    """The deferred names the profile's tools declare — by name, or by the
    ``mcp__<server>__*`` entry that stands for the server's tools (the
    runtime matches the pattern, so the entry stays in ``--tools``) — each
    once, in the profile's order."""
    held: list[str] = []
    for entry in tools:
        if MCP_SERVER_TOOLS.match(entry):
            under = [name for name in deferred if name.startswith(entry[:-1])]
        else:
            under = [entry] if entry in deferred else []
        held += [name for name in under if name not in held]
    return tuple(held)


def narrow_pi_profile(
    profile: AgentProfile,
    *,
    tools: Collection[str] | None,
    instructions: str,
    env: Mapping[str, str] | None,
    deferred: Collection[str] | None = None,
    model: str | None = None,
    fallback_models: Collection[str] | None = None,
) -> PiProfile:
    """This driver's ``ProfileNarrowing`` (``crucible.ports.entitlement``): the
    agent's profile as one conversation's process gets it. ``--tools`` keeps
    only the names allowed — built-ins included, since it is one list, and a
    server's tools the profile declares as ``mcp__<server>__*`` as the names
    of them the conversation was given — so a tool the conversation was not
    given is not offered to the model either;
    the instructions follow the profile's own appended prompt; the env is the
    conversation's (its manifest among it).

    A deferred tool stays in ``--tools`` (a name not there is not registered
    at all, and nothing could load it) and is named in ``TOOL_DEFERRED``: the
    bridge registers it as deferred and takes it off the declared set when the
    session starts, the runtime's ``tool_search`` is added to the list so the
    model can load it, and the prompt names what can be loaded. ``deferred``
    names tools exactly; one the profile declares under ``mcp__<server>__*``
    is held as one it names — a model is
    not told about the tools it was not told about any other way. The env is
    part of what a process is started with, so a change restarts it — as is
    the model (``provider/model``) and the fallback list, when given."""
    base = require_pi_profile(profile)
    if model is not None:
        # A model called through the engine's proxy (the route is in the env)
        # goes by the proxied provider's name in the process.
        provider, _, name = (proxied_ref(model) if env and MODEL_PROXY_ENV in env else model).partition("/")
        base = dataclasses.replace(base, provider=provider, model=name)
    if fallback_models is not None:
        base = dataclasses.replace(base, fallback_models=tuple(fallback_models))
    if tools is not None:
        base = dataclasses.replace(base, tools=kept_tools(base.tools, tuple(tools)))
    held = _held_tools(base.tools, tuple(deferred or ()))
    if held:
        if TOOL_SEARCH not in base.tools:
            base = dataclasses.replace(base, tools=(*base.tools, TOOL_SEARCH))
        env = {**(env or {}), DEFERRED_ENV: ",".join(held)}
        instructions = "\n\n".join(p for p in (instructions.strip(), DEFERRED_NOTE % ", ".join(held)) if p)
    if instructions.strip():
        joined = "\n\n".join(p for p in (base.append_system_prompt, instructions.strip()) if p)
        base = dataclasses.replace(base, append_system_prompt=joined)
    return with_tool_env(base, env)
