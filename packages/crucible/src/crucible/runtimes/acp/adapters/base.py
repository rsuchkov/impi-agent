"""Adapter: what one ACP program needs that the protocol does not say.

The driver starts a process, opens a session over its stdio, serves it the
engine's tools and holds its turns to the engine's limits — the same for every
adapter. An adapter fills in the rest: which executable, the environment that
points it at the agent's own home and account, how the port's built-in tool
names (``read``, ``bash``, …) are spelt in that runtime, and the session options
its model and effort are set with."""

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

    def session_meta(self, builtins: Sequence[str]) -> dict[str, Any]:
        """What goes in a session's ``_meta`` beside the standard fields: here
        the runtime's own option that keeps its built-ins to ``builtins``."""
        ...
