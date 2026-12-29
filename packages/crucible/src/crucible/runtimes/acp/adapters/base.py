# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Adapter: what one ACP program needs that the protocol does not say.

The driver starts a process, opens a session over its stdio, serves it the
engine's tools and holds its turns to the engine's limits — the same for every
adapter. An adapter fills in the rest: which executable, the environment that
points it at the agent's own home and account, how the port's built-in tool
names (``read``, ``bash``, …) are spelt in that runtime, the session options
its model and effort are set with, how the agent's skills are laid out for it,
what of its own it must not read from its home (``prepare_home``), and what its own metadata on
a call or a turn says (which tool, which model)
— the protocol's generic half reads none of a runtime's own keys."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from crucible.ports.agent import AgentSpec
from crucible.ports.agent.confirmation import FileChange

# The name the session knows the engine's server by, and what a tool of it is
# called to the driver — the SDK's name for an MCP tool.
ENGINE_SERVER_NAME = "engine"
ENGINE_TOOL_PREFIX = f"mcp__{ENGINE_SERVER_NAME}__"


def never_asked_refusals(spec: AgentSpec, never_asked: Mapping[str, str]) -> list[str]:
    """A refusal for each built-in ``spec`` asks a person about
    (``runtime.confirm``) that the runtime runs without asking the client
    first — ``never_asked`` maps such a port word to why — since no card could
    ever stand before its calls."""
    return [
        f"runtime.confirm {name!r} is never asked about on this runtime: {never_asked[name]} "
        "(take it out of confirm, or out of tools)"
        for name in spec.builtins_to_confirm if name in never_asked
    ]


@dataclass(frozen=True)
class SessionTraits:
    """How a runtime takes a session, where the adapters differ. The defaults
    are the protocol's own way; an adapter says what it does otherwise."""

    # The agent's system prompt goes with the session (``systemPrompt``).
    # Without it the prompt is part of what the engine lays out before the
    # process starts (``Adapter.lay_out_agent``).
    takes_system_prompt: bool = True
    # The session options go with the request that opens it. Without it each
    # is set once the session is open.
    takes_options: bool = True
    # A conversation goes on in a copy of its session (``session/fork``): the
    # runtime keeps a session to the prompt and the tools it was opened with,
    # and only a copy takes the agent's present ones. The session copied is
    # then deleted.
    resumes_by_fork: bool = False
    # The commands a session lists tell the agent the engine laid out from the
    # runtime's own (``Adapter.runs_own_agent``): waited for as it opens.
    commands_tell_agent: bool = False


@dataclass(frozen=True)
class AgentLayout:
    """What a process is started with when the agent is laid out in files:
    the arguments that name it, and the directory the process and its session
    are opened in."""

    arguments: tuple[str, ...]
    cwd: Path


class Adapter(Protocol):
    # The word a profile names this adapter by (``AcpProfile.adapter``), and
    # the directory a home is kept under for it (``runtime_home``).
    kind: str
    # The one model provider the runtime calls, as ``runtime.provider`` and a
    # model's ``provider/model`` name it.
    provider: str
    # The executable the driver starts; what confinement lets it read.
    program: str
    # The session modes in which the runtime still asks the client before
    # the calls the engine answers (a permission request): in any other mode
    # it runs its built-ins unasked, and ``runtime.confirm`` and the refusals
    # of a write into its home or of one that names no file no longer stand
    # before them — only the process's confinement does. The allowlist of
    # built-ins still holds where the runtime is started with only those
    # built-ins (``session_meta``, ``environment``); a built-in it cannot
    # leave out was held back by the asking alone, and now runs.
    asking_modes: frozenset[str]
    # How the runtime takes a session (``SessionTraits``).
    traits: SessionTraits

    def command(self) -> list[str]:
        """The program and its arguments, before those that name an agent laid
        out as files (``AgentLayout.arguments``)."""
        ...

    def environment(self, home: Path, granted: Mapping[str, str], builtins: Sequence[str]) -> dict[str, str]:
        """The runtime's own environment for a process whose home is ``home``
        and whose built-ins are ``builtins`` (the runtime's names): where its
        settings and account live, what it must not send home, the settings
        that keep it to those built-ins where the runtime reads them from its
        environment, and the engine's model key (``granted``, the engine's
        grant to this agent) under the name this runtime reads it by."""
        ...

    def fixed_environment(self, home: Path) -> dict[str, str]:
        """The variables of ``environment`` that hold under confinement too,
        whatever the scope says: a runtime that finds its own files by the
        user's home (``HOME``) has no other way to them. Empty for one that is
        pointed at its home by a variable of its own."""
        ...

    def environment_as_root(self) -> dict[str, str]:
        """The variables this runtime needs where its process is its sandbox's
        own root (user id 0, with no power over the machine beneath): one that
        refuses some of what it does to a root is told it is in a sandbox.
        Empty for one that makes no difference of it."""
        ...

    def refusals(self, spec: AgentSpec) -> list[str]:
        """What of ``spec`` this adapter's runtime cannot honour beside what
        no adapter here does, each in a sentence the profile's author acts on."""
        ...

    def is_builtin(self, name: str) -> bool:
        """Whether ``name`` is one of the port's built-in tool words this
        runtime has a tool for. Any other name in an allowlist is a typed
        tool the engine serves."""
        ...

    def builtin_tools(self, names: Iterable[str], *, skills: bool) -> tuple[str, ...]:
        """The runtime's own names for the built-ins among ``names``, in order
        and once each; with the tool that runs a skill when ``skills``."""
        ...

    def session_options(self, *, model: str | None, thinking: str) -> list[Any]:
        """The session options a new or resumed session is opened with: the
        model, the effort the port's thinking level maps to, and the mode in
        which the runtime asks the client before the calls it asks about."""
        ...

    def lay_out_skills(self, kit: Path, agent: str, skills: Sequence[str]) -> None:
        """Lay ``agent``'s skills (absolute directories) out in ``kit`` —
        the engine's directory beside the home — the way this runtime takes a
        kit of its own, and leave nothing else in it."""
        ...

    def lay_out_agent(
        self, kit: Path, *, prompt: str, builtins: Sequence[str], skills: Sequence[str], working_dir: Path,
    ) -> AgentLayout | None:
        """Write the agent into ``kit`` for a runtime that takes one as files:
        its system prompt, its built-ins (the runtime's names), its skills and
        the directory it works in. None for a runtime that takes all of it
        with the session — and for no other: one that says it takes no system
        prompt and lays none out is not started."""
        ...

    def additional_directories(self, skills_kit: Path | None) -> list[str]:
        """The directories beside its cwd a session is opened with
        (``additionalDirectories``): where this runtime finds the skills kit,
        when it takes one so; empty otherwise."""
        ...

    def prepare_home(self, home: Path, granted: Mapping[str, str]) -> None:
        """Make ``home`` ready before a process starts: clear it of what the
        runtime would read there as its own — settings files, instructions,
        hooks, skills — and of a key it stored, and write the engine's own
        settings where the runtime takes them only from a file (``granted``
        says whether it has a key). The home is the process's to write, so
        whatever such a file holds may be the model's planting, and what the
        engine did not hand the agent must not exist for it; a runtime that
        prefers a key it stored over the one it is handed would never see a
        key changed or withdrawn. The login and the runtime's state stay.
        Nothing for a runtime told to read none of its own."""
        ...

    def delete_command(self, session_id: str) -> list[str]:
        """The arguments with which the program deletes a session it keeps in
        its home, for a runtime with no ``session/delete``; empty for one that
        has it."""
        ...

    def delete_leftovers(self, home: Path, session_id: str) -> None:
        """Delete what of a session ``delete_command`` leaves in ``home``."""
        ...

    def session_meta(self, builtins: Sequence[str], skills_kit: Path | None) -> dict[str, Any]:
        """What goes in a session's ``_meta`` beside the standard fields: the
        runtime's own options — its built-ins kept to ``builtins``, the
        settings of its own it must not read, and the kit to load (None
        when nothing was laid out for the agent)."""
        ...

    def tool_named(self, call: Mapping[str, Any]) -> str:
        """The tool a call (a ``tool_call`` update or a permission request's
        call, as a dict) is of, as this runtime's own metadata on it says; ""
        when it says nothing and the protocol's fields decide."""
        ...

    def runs_own_agent(self, commands: Collection[str]) -> bool:
        """Whether a session that lists ``commands`` runs the runtime's own
        agent, with its own tools and prompt, and not the one laid out for it:
        asked where ``SessionTraits.commands_tell_agent`` says they tell."""
        ...

    def command_run(self, args: Mapping[str, Any]) -> str:
        """The command a call with this input would run, "" for one that runs
        none — what a person asked about it reads."""
        ...

    def changes_made(self, tool: str, args: Mapping[str, Any], shown: tuple[FileChange, ...]) -> tuple[FileChange, ...]:
        """The changes a call of ``tool`` with this input would make, given
        those its content shows: what the runtime's diff leaves out and its
        input says (that every occurrence is replaced, not the one shown). A
        change shown as something else than it is goes: the person then reads
        the input itself."""
        ...

    def failure_said(self, text: str) -> str:
        """The failure a turn's text tells of, for a runtime that writes a
        failed model call as the answer: asked only of a turn that reported no
        usage, so an answer quoting such words is not taken for one. "" when
        the text tells of none."""
        ...

    def model_named(self, meta: Any) -> str:
        """The model that answered, as this runtime's own metadata on a usage
        update or on the prompt's response names it; "" when it does not."""
        ...
