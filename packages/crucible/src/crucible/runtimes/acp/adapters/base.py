"""Adapter: what one ACP program needs that the protocol does not say.

The driver starts a process, opens a session over its stdio, serves it the
engine's tools and holds its turns to the engine's limits — the same for every
adapter. An adapter fills in the rest: which executable, the environment that
points it at the agent's own home and account, how the port's built-in tool
names (``read``, ``bash``, …) are spelt in that runtime, the session options
its model and effort are set with, how the agent's skills are laid out for it,
what of its own it must not read from its home (``clear_home``), and what its own metadata on
a call or a turn says (which tool, which model)
— the protocol's generic half reads none of a runtime's own keys."""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from crucible.ports.agent import AgentSpec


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

    def command(self) -> list[str]:
        """The program and its arguments, as started."""
        ...

    def environment(self, home: Path, granted: Mapping[str, str], builtins: Sequence[str]) -> dict[str, str]:
        """The runtime's own environment for a process whose home is ``home``
        and whose built-ins are ``builtins`` (the runtime's names): where its
        settings and account live, what it must not send home, the settings
        that keep it to those built-ins where the runtime reads them from its
        environment, and the engine's model key (``granted``, the engine's
        grant to this agent) under the name this runtime reads it by."""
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

    def additional_directories(self, skills_kit: Path | None) -> list[str]:
        """The directories beside its cwd a session is opened with
        (``additionalDirectories``): where this runtime finds the skills kit,
        when it takes one so; empty otherwise."""
        ...

    def clear_home(self, home: Path) -> None:
        """Clear ``home``, before a process starts, of what the runtime would
        read there as its own — settings files, instructions, hooks, skills —
        and of a key it stored: the home is the process's to write, so
        whatever such a file holds may be the model's planting, and what the
        engine did not hand the agent must not exist for it; a runtime that
        prefers a key it stored over the one it is handed would never see a
        key changed or withdrawn. The login and the runtime's state stay.
        Nothing for a runtime told to read none of its own."""
        ...

    def session_meta(self, builtins: Sequence[str], skills_kit: Path | None) -> dict[str, Any]:
        """What goes in a session's ``_meta`` beside the standard fields: the
        runtime's own options — its built-ins kept to ``builtins``, the
        settings of its own it must not read, and the skills kit to load
        (None when the agent has no skills)."""
        ...

    def tool_named(self, call: Mapping[str, Any]) -> str:
        """The tool a call (a ``tool_call`` update or a permission request's
        call, as a dict) is of, as this runtime's own metadata on it says; ""
        when it says nothing and the protocol's fields decide."""
        ...

    def model_named(self, meta: Any) -> str:
        """The model that answered, as this runtime's own metadata on a usage
        update or on the prompt's response names it; "" when it does not."""
        ...
