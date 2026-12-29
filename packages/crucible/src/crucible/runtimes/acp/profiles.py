# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AcpProfile: the ACP-side runtime configuration of one agent.

A profile is the agent's own directory (``SYSTEM.md``, the agent's system
prompt, and the directory it works in) plus what the
driver bakes into a session — the adapter that runs it, the tools it may use,
the model — and what it reads per turn. Building profiles from ``agent.yaml``
is the job of ``crucible.profiles``; this module only defines the shape the
ACP driver consumes, and refuses at build time what this runtime cannot do.
"""

import dataclasses
import hashlib
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from crucible.ports.agent import AgentProfile, AgentSpec
from crucible.ports.agent.runtime import MODEL_PROXY_ENV
from crucible.ports.agent.spec import DEFAULT_IDLE_TIMEOUT_S, SYSTEM_PROMPT_OVERRIDE
from crucible.ports.tool_service import ToolDoor
from crucible.runtimes.acp.adapters import Adapter
from crucible.runtimes.common.narrowing import kept_tools

# Thinking levels the port names that this runtime has no setting for: its
# effort starts at low, and "off" would promise what the model does not do.
THINKING_UNSUPPORTED = ("off", "minimal")


@dataclass(frozen=True)
class AcpProfile:
    name: str
    config_dir: Path  # the agent's own directory: SYSTEM.md, skills/, where it works
    adapter: str  # which adapter runs it (``Adapter.kind``)
    # The one model provider that adapter calls (``Adapter.provider``): what a
    # model named ``provider/model`` for a conversation must be of.
    provider: str
    timeout: float
    # The unified capability allowlist in the port's words: built-in tool
    # names (read/bash/edit/write/...) the adapter translates into its own,
    # and typed tool names the engine serves. Empty = no tools at all.
    tools: tuple[str, ...] = ()
    # The built-ins of ``tools`` (the port's words) a person is asked about
    # before each call: a permission request for one waits on the engine's
    # card instead of being answered from the allowlist alone.
    builtins_to_confirm: tuple[str, ...] = ()
    # Skill directories (absolute) this agent gets; the runtime is pointed at
    # exactly these, nothing is discovered.
    skills: tuple[str, ...] = ()
    model: str | None = None
    # Per-agent env for this profile's processes (merged on top of the
    # runtime's shared env). Carries per-agent secrets, which must NOT be
    # shared across agents.
    env: Mapping[str, str] = field(default_factory=dict)
    # Names (globs allowed) of the engine's environment variables this agent's
    # processes inherit beside the base set; ``inherit_all`` hands over the
    # whole environment instead — for an agent that is part of the engine.
    inherit: tuple[str, ...] = ()
    inherit_all: bool = False
    system_prompt_mode: str = SYSTEM_PROMPT_OVERRIDE
    # Extra text after the agent's system prompt, e.g. gateway-specific
    # response-formatting rules. "" = nothing appended.
    append_system_prompt: str = ""
    # Whether the system prompt also explains the envelope the flow wraps each
    # prompt in (ports/agent/envelope.py), ahead of ``append_system_prompt``.
    envelope_note: bool = True
    # The port's thinking level; "" = the adapter's default.
    thinking: str = ""
    # Read per turn like ``timeout``, so neither is part of the spawn
    # fingerprint: seconds without an event before the turn is called stalled
    # (0 = never), and active seconds after which the model is told to wrap up
    # (0 = never).
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT_S
    wrap_up_after: float = 0.0
    # Where the engine's typed tools are served and the agent's token for it:
    # handed to the session as an MCP server, never put in the process's
    # environment. None = the agent has no typed tools.
    tool_door: ToolDoor | None = None
    # Whether a client may put the session in another of the adapter's modes
    # and run the adapter's own commands (``AgentSpec.session_control``): off,
    # the session stays in the mode that asks the engine, and a prompt read
    # as a command is refused (on, only one the call hands as a person's
    # passes). Part of the spawn fingerprint, so turning it
    # off restarts the process in the asking mode.
    session_control: bool = False
    # Whether a turn given a folder to work in is told that folder's
    # instructions (``AgentSpec.project_instructions``): their text goes after
    # ``append_system_prompt``, so a change in them restarts the process.
    project_instructions: bool = False


def build_acp_profile(spec: AgentSpec, *, adapter: Adapter) -> AcpProfile:
    """Map a neutral ``AgentSpec`` onto this driver's profile for ``adapter``,
    or raise ValueError naming what the spec asks for that this runtime has
    not: a setting silently dropped would run the agent other than its
    profile says. Per-agent env (the model key one agent answers with) is
    layered on at the composition root."""
    refused = refusals(spec, adapter)
    if refused:
        raise ValueError(f"agent {spec.name}: " + "; ".join(refused))
    return AcpProfile(
        name=spec.name,
        config_dir=spec.profile_dir,
        adapter=adapter.kind,
        provider=adapter.provider,
        timeout=spec.timeout,
        tools=spec.tools,
        builtins_to_confirm=spec.builtins_to_confirm,
        skills=spec.skills,
        model=spec.model,
        inherit=spec.inherit,
        system_prompt_mode=spec.system_prompt_mode,
        thinking=spec.thinking,
        idle_timeout=spec.idle_timeout,
        wrap_up_after=spec.wrap_up_after,
        session_control=spec.session_control,
        project_instructions=spec.project_instructions,
    )


def refusals(spec: AgentSpec, adapter: Adapter) -> list[str]:
    """What of ``spec`` this runtime, on ``adapter``, cannot honour, each in a
    sentence the profile's author acts on: what no adapter here does, then
    what this one does not (``Adapter.refusals``). Empty when the spec fits."""
    found: list[str] = []
    if spec.provider and spec.provider != adapter.provider:
        found.append(
            f"runtime.provider {spec.provider!r}: this runtime calls {adapter.provider} alone (leave it out, or name it)"
        )
    if spec.loop_guard is not None:
        found.append("runtime.loop_guard is not available on this runtime")
    if spec.fallback_models:
        found.append("runtime.fallback_models is not available on this runtime")
    if spec.budget.tokens_per_turn:
        found.append("runtime.budget.tokens_per_turn is not available on this runtime (the daily budgets are)")
    if spec.thinking in THINKING_UNSUPPORTED:
        found.append(f"runtime.thinking {spec.thinking!r} is not available on this runtime (low and above are)")
    if spec.models:
        found.append("runtime.models is not available on this runtime")
    found += [
        f"runtime.confirm {name!r} is not a built-in tool of this runtime: a typed tool asks by its own "
        "declaration, and only a built-in's calls are asked about here"
        for name in spec.builtins_to_confirm if not adapter.is_builtin(name)
    ]
    return found + adapter.refusals(spec)


def require_acp_profile(profile: AgentProfile) -> AcpProfile:
    """Narrow the opaque port profile at the driver boundary (no cast upstream)."""
    if not isinstance(profile, AcpProfile):
        raise TypeError(f"AcpRuntime needs an AcpProfile, got {type(profile).__name__}")
    return profile


def narrow_acp_profile(
    profile: AgentProfile,
    *,
    tools: Collection[str] | None,
    instructions: str,
    env: Mapping[str, str] | None,
    deferred: Collection[str] | None = None,
    model: str | None = None,
    fallback_models: Collection[str] | None = None,
) -> AcpProfile:
    """This driver's ``ProfileNarrowing``: the agent's profile as one
    conversation's process gets it — the tools kept to the names allowed
    (built-ins included: one list), the instructions after the profile's own
    appended prompt, the env the conversation's, the model (``provider/model``)
    when the conversation runs on one of the provider's. Each is part of what
    a process is started with, so a change restarts it. Nothing is deferred:
    the adapter declares every tool it is handed. ValueError for what this
    runtime cannot run — models to fall back to, another provider's model, or
    one called through the engine's proxy (``MODEL_PROXY_ENV`` in the env),
    which the adapter is not pointed at yet; the application's narrowing says
    it as the port's ``ModelNotAllowed``, which this driver does not import
    (the entitlement port speaks of chat)."""
    base = require_acp_profile(profile)
    if fallback_models:
        raise ValueError("fallback models are not available on this runtime")
    if model is not None:
        provider, _, name = model.partition("/")
        if env and MODEL_PROXY_ENV in env:
            raise ValueError(f"model {model!r} is called through the engine's proxy, which this runtime does not use yet")
        if provider != base.provider:
            raise ValueError(f"model {model!r}: this runtime calls {base.provider} alone")
        base = dataclasses.replace(base, model=name)
    if tools is not None:
        base = dataclasses.replace(base, tools=kept_tools(base.tools, tuple(tools)))
    if instructions:
        appended = "\n\n".join(part for part in (base.append_system_prompt, instructions) if part)
        base = dataclasses.replace(base, append_system_prompt=appended)
    if env is not None:
        base = dataclasses.replace(base, env=dict(env))
    return base


def spawn_fingerprint(profile: AcpProfile) -> str:
    """What a session was started with, as one string: everything the driver
    bakes into the adapter's session — its tools, skills, model, environment,
    system prompt additions — and nothing it reads per turn (the timeout). A
    session whose profile stops matching is restarted. A digest, so the
    environment's secrets never appear in a log that names it."""
    baked = {
        "config_dir": str(profile.config_dir),
        "adapter": profile.adapter,
        "provider": profile.provider,
        "tools": list(profile.tools),
        "builtins_to_confirm": list(profile.builtins_to_confirm),
        "skills": list(profile.skills),
        "model": profile.model,
        "env": sorted(profile.env.items()),
        "inherit": list(profile.inherit),
        "inherit_all": profile.inherit_all,
        "system_prompt_mode": profile.system_prompt_mode,
        "append_system_prompt": profile.append_system_prompt,
        "envelope_note": profile.envelope_note,
        "thinking": profile.thinking,
        "tool_door": [profile.tool_door.url, profile.tool_door.token] if profile.tool_door else None,
        "session_control": profile.session_control,
    }
    return hashlib.sha256(json.dumps(baked, sort_keys=True).encode()).hexdigest()
