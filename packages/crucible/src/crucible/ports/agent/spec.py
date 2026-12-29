# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""AgentSpec: one agent's neutral, runtime-agnostic configuration.

The machine half of the profile (``agent.yaml``). The personality half is the
``SYSTEM.md`` beside it, which the engine never reads: its driver hands the
file to the runtime as the system prompt. A concrete runtime maps this spec
onto its own profile; this type names no runtime, so profile loading and the
registry stay independent of any backend.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from crucible.ports.agent.confinement import ConfinementLevel
from crucible.ports.turn import (
    CREDENTIAL_PLATFORM,
    credential_kind,
)

# The personality beside agent.yaml: the one file a runtime is handed as its
# system prompt, whichever runtime it is.
SYSTEM_PROMPT_FILE = "SYSTEM.md"
# How the runtime is handed it: in place of its own system prompt (the
# default — a chat agent's personality is the whole prompt, and a coding
# runtime's own prompt speaks of files and shells it has not been given), or
# after it.
SYSTEM_PROMPT_OVERRIDE = "override"
SYSTEM_PROMPT_APPEND = "append"
SYSTEM_PROMPT_MODES = (SYSTEM_PROMPT_OVERRIDE, SYSTEM_PROMPT_APPEND)


def check_system_prompt_mode(value: str) -> str:
    """``value`` as a mode, or ValueError naming the ones there are."""
    mode = value.strip().lower()
    if mode not in SYSTEM_PROMPT_MODES:
        raise ValueError(f"system prompt mode {value!r} is not one of {', '.join(SYSTEM_PROMPT_MODES)}")
    return mode


DEFAULT_IDLE_TIMEOUT_S = 120.0
# The failure texts a turn moves on to a fallback model for, beside what the
# runtime retries on its own: a gateway answering a request error for a model
# it cannot reach (LiteLLM's wording) is, to the person, a service that is down.
DEFAULT_FALLBACK_ON = ("There are no healthy deployments",)
# The levels ``AgentSpec.thinking`` may name, least to most. The scale is the
# port's; a runtime driver maps it onto its own setting (one driver's happens
# to spell the same words).
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def check_thinking_level(value: str) -> str:
    """``value`` as a level, or ValueError naming the ones there are."""
    level = value.strip().lower()
    if level not in THINKING_LEVELS:
        raise ValueError(f"thinking level {value!r} is not one of {', '.join(THINKING_LEVELS)}")
    return level


# What a trusted agent is handed of the asker's conversation: the task alone,
# or the conversation so far as well (where the platform keeps it).
TRUST_CONTEXT_TASK = "task"
TRUST_CONTEXT_CONVERSATION = "conversation"
TRUST_CONTEXTS = (TRUST_CONTEXT_TASK, TRUST_CONTEXT_CONVERSATION)
# How an agent keeps the turns on tasks handed to it: a session per task, or one
# per asking conversation (the same project, the same fields, remembered).
DELEGATION_SESSION_PER_TASK = "per_task"
DELEGATION_SESSION_PER_CONVERSATION = "per_conversation"
DELEGATION_SESSIONS = (DELEGATION_SESSION_PER_TASK, DELEGATION_SESSION_PER_CONVERSATION)


@dataclass(frozen=True)
class Budget:
    """What an agent may spend at the model: tokens in one turn, and tokens or
    dollars (the runtime's own estimate) in one calendar day, UTC — for the
    agent as a whole and for each person it answers. 0 = no limit of that kind."""

    tokens_per_turn: int = 0
    tokens_per_day: int = 0
    usd_per_day: float = 0.0
    tokens_per_day_per_person: int = 0
    usd_per_day_per_person: float = 0.0

    @property
    def daily(self) -> bool:
        """Whether any rule needs the day's spending read before a turn."""
        return bool(self.tokens_per_day or self.usd_per_day or self.tokens_per_day_per_person or self.usd_per_day_per_person)


BUDGET_KEYS = ("tokens_per_turn", "tokens_per_day", "usd_per_day", "tokens_per_day_per_person", "usd_per_day_per_person")


@dataclass(frozen=True)
class TrustedAgent:
    """An agent this one hands tasks to without a card, as the person it acts
    for — the same person, the same deployment: a specialist of its own that
    only knows more of one area. ``secrets`` names the turn secrets handed
    over (none by default), ``connections`` the providers whose connected
    accounts of the person's are (none by default: a specialist for one
    system gets that system's, not every account the person has), ``context``
    whether the conversation so far goes with the task, ``outlives_turn``
    whether a task not awaited goes on once the asker's turn ends — answered
    as a turn of the asker's later, as ``delegate``'s tasks are — or is
    called off with that turn (the default: what it was handed was the
    turn's)."""

    name: str
    secrets: tuple[str, ...] = ()
    connections: tuple[str, ...] = ()
    context: str = TRUST_CONTEXT_TASK
    outlives_turn: bool = False


@dataclass(frozen=True)
class ModelOption:
    """A model a conversation of this agent may be entitled to run on
    (``runtime.models``, ``Entitlement.model``): its ``provider/model`` and
    what it is called with (``CREDENTIAL_*``)."""

    ref: str
    credential: str = CREDENTIAL_PLATFORM


@dataclass(frozen=True)
class AgentSpec:
    name: str
    display_name: str
    role: str
    description: str
    profile_dir: Path  # the agent's config dir == the runtime's cwd
    # The runtime the agent runs on, by the application's word for it
    # (``runtime.kind``; the deployment's default when the profile names
    # none). The loader checks the word against the application's list and
    # never reads it otherwise; the application picks the driver by it.
    runtime: str = ""
    # How the runtime is handed ``SYSTEM.md``: ``SYSTEM_PROMPT_OVERRIDE`` (in
    # place of its own prompt) or ``SYSTEM_PROMPT_APPEND`` (after it).
    system_prompt_mode: str = SYSTEM_PROMPT_OVERRIDE
    provider: str | None = None
    model: str | None = None
    timeout: float = 180.0
    # The unified capability allowlist: built-in tool names (e.g. read/bash),
    # extension tool names, and typed tool names alike.
    tools: tuple[str, ...] = ()
    # The built-in tools of ``tools`` a person is asked about before each call
    # (``runtime.confirm``): the agent has them, and every call waits on a
    # yes — the card a typed tool that must be confirmed puts up, with its
    # windows. A subset of ``tools``, checked when the profile loads; a
    # runtime refuses a name it has no built-in tool of.
    builtins_to_confirm: tuple[str, ...] = ()
    # What of ``tools`` a conversation on a gateway may use, by gateway kind
    # (``ports.chat.gateway.GATEWAY_*``): a gateway named here gets only these
    # (a subset of ``tools``, checked when the profile loads); one not named
    # gets them all. Empty: every gateway gets every tool.
    tools_by_gateway: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # The tools a channel's conversation — the channel, a thread in it — may
    # use, on any gateway (``runtime.tools_in_channels``); None = no narrowing.
    tools_in_channels: tuple[str, ...] | None = None
    # Models a conversation may be entitled to beside the agent's own
    # (``runtime.models``): the application names one of them in its
    # ``Entitlement.model``, and any other is refused. Empty: the agent's own
    # model, for every conversation.
    models: tuple[ModelOption, ...] = ()
    # What of ``tools`` a conversation may use by what its model is called with
    # (``runtime.tools_by_credential``), keyed ``platform`` or ``connection``:
    # a conversation on a person's own account may be kept from the tools
    # that act for the deployment. Empty: every credential gets every tool.
    tools_by_credential: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # The skills this agent gets, as absolute paths — the store resolves a bare
    # name to the profile's own ``skills/<name>``. No ambient discovery: an agent
    # gets exactly these.
    skills: tuple[str, ...] = ()
    # Names of variables in the ENGINE's environment that this agent's runtime
    # process may inherit, beside the base set every process gets (PATH, HOME,
    # the user, locale, proxies, certificates, and the runtime's own). A runtime
    # process is handed what the engine grants it, never everything the engine
    # happens to hold: the
    # difference is the engine's entire secret set. Globs are allowed
    # (``MYSERVICE_*``), checked by ``inherited_env.check_inherited_env``.
    inherit: tuple[str, ...] = ()
    # How far this agent's processes are confined; None = the deployment's
    # default. Paths beyond its own it may read or write, for a skill that
    # needs more (a mounted checkout, a cache it keeps) — absolute here; the
    # profile may give them relative to its own directory.
    confinement: ConfinementLevel | None = None
    confinement_readable: tuple[Path, ...] = ()
    confinement_writable: tuple[Path, ...] = ()
    # TCP ports its confined processes may connect to beside the deployment's
    # (an internal service on a port of its own); nothing when the deployment
    # does not restrict the network.
    network_ports: tuple[int, ...] = ()
    # Directories this agent shares with every other agent naming the same
    # — by name; the application keeps them under one root and tells each
    # process where its are. Where two agents exchange files on a task.
    shared_dirs: tuple[str, ...] = ()
    # Models to turn to, in order, when a turn's model fails in a way the
    # runtime retries (an overloaded or unreachable service), as
    # ``provider/model`` (``model_ref.check_model_ref``). The runtime skips
    # the agent's own model and repeats when it starts a process.
    fallback_models: tuple[str, ...] = ()
    # Regular expressions over a failure's text: one that matches moves the
    # turn on to the fallback models as a retried failure does, whatever the
    # runtime's own classifier says of it (``runtime.fallback_on``).
    fallback_on: tuple[str, ...] = DEFAULT_FALLBACK_ON
    # How much the model reasons before it answers, one of ``THINKING_LEVELS``;
    # "" = the runtime's own default. A level, not a token count: the runtime
    # knows what each means for the model at hand.
    thinking: str = ""
    # How long a turn may go without a sign of life from the runtime — no text,
    # no reasoning, no tool activity — before it is called stalled and stopped;
    # not counted while a tool runs or a person is being waited on. 0 = never.
    idle_timeout: float = DEFAULT_IDLE_TIMEOUT_S
    # Active seconds after which the model is told, once, to stop calling tools
    # and say what is done and what is left (``WRAP_UP_NOTE``); the hard
    # ``timeout`` stays as the ceiling. 0 = never.
    wrap_up_after: float = 0.0
    # The agent's loop guard, as written in the profile: ``True`` for the
    # runtime's defaults, a map of limits (``repeat``, ``same_result``,
    # ``calls``), or None — off, the default. What the limits mean and what a
    # guard does is the runtime's (its extension reads the value); the engine
    # only hands it on.
    loop_guard: bool | Mapping[str, int] | None = None
    # An agent nobody talks to: no gateway of its own, reached only when
    # another agent hands it a task (``ports.delegation``). The application
    # runs it without a platform account; the directory lists it without one.
    headless: bool = False
    # Agents this one hands tasks to without a card, as the person, with what
    # each entry says of the person's (``ask_agent``); every other agent is
    # handed a task with a card and nothing of the person's (``delegate``).
    trusted_agents: tuple[TrustedAgent, ...] = ()
    # How this agent keeps the turns on tasks handed to it (``DELEGATION_SESSIONS``).
    delegation_session: str = DELEGATION_SESSION_PER_TASK
    # What it may spend at the model (``runtime.budget``); none by default.
    budget: Budget = Budget()
    # Whether a client may choose the runtime's session mode and run its own
    # commands (``runtime.session_control``, ``ports.agent.session_control``):
    # a mode in which the runtime stops asking is one in which the engine is
    # not asked either. Off by default; a runtime without modes refuses it.
    session_control: bool = False
    # Whether a turn a client gave a folder to work in is told what that folder
    # says to whoever works on it (``runtime.project_instructions``): its
    # AGENTS.md and CLAUDE.md, read by the engine as text. Off by default: the
    # agent may write there, and so may whoever the project comes from.
    project_instructions: bool = False

    def trust_in(self, name: str) -> TrustedAgent | None:
        """What this agent hands ``name`` of the person's, or None: not trusted."""
        return next((t for t in self.trusted_agents if t.name == name), None)

    def tools_on(self, gateway: str) -> tuple[str, ...] | None:
        """The tools a conversation on ``gateway`` may use: the gateway's own
        list, or None for the agent's whole ``tools``."""
        for kind, names in self.tools_by_gateway:
            if kind == gateway:
                return names
        return None

    def tools_with(self, credential: str) -> tuple[str, ...] | None:
        """The tools a conversation whose model is called with ``credential``
        may use (``tools_by_credential``, by the credential's kind), or None
        for the agent's whole ``tools``."""
        kind = credential_kind(credential)
        for key, names in self.tools_by_credential:
            if key == kind:
                return names
        return None

    @property
    def own_model(self) -> str:
        """The agent's own model as ``provider/model``, "" when the profile
        leaves either to the deployment's default."""
        return f"{self.provider}/{self.model}" if self.provider and self.model else ""

    def model_option(self, ref: str) -> ModelOption | None:
        """The option a conversation entitled to ``ref`` runs on: the agent's
        own model, with the platform's credential, or one of ``models``; None
        when the agent may not run it."""
        if ref and ref == self.own_model:
            return ModelOption(ref)
        return next((option for option in self.models if option.ref == ref), None)
