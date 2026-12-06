"""Adapter: what one ACP program needs that the protocol does not say.

The driver starts a process, opens a session over its stdio, serves it the
engine's tools and holds its turns to the engine's limits — the same for every
adapter. An adapter fills in the rest: which executable, the environment that
points it at the agent's own home and account, how the port's built-in tool
names (``read``, ``bash``, …) are spelt in that runtime, the session options
its model and effort are set with, how the agent's skills are laid out for it,
and what its own metadata on a call or a turn says (which tool, which model)
— the protocol's generic half reads none of a runtime's own keys."""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol


class Adapter(Protocol):
    # The word a profile names this adapter by (``AcpProfile.adapter``), and
    # the directory a home is kept under for it (``runtime_home``).
    kind: str
    # The executable the driver starts; what confinement lets it read.
    program: str

    def command(self) -> list[str]:
        """The program and its arguments, as started."""
        ...

    def environment(self, home: Path, granted: Mapping[str, str]) -> dict[str, str]:
        """The runtime's own environment for a process whose home is ``home``:
        where its settings and account live, what it must not send home, and
        the engine's model key (``granted``, the engine's grant to this agent)
        under the name this runtime reads it by."""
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
        which every tool is asked about."""
        ...

    def lay_out_skills(self, kit: Path, agent: str, skills: Sequence[str]) -> None:
        """Lay ``agent``'s skills (absolute directories) out in ``kit`` —
        the engine's directory beside the home — the way this runtime takes a
        kit of its own, and leave nothing else in it."""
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
