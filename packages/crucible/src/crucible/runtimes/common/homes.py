"""Where a runtime keeps what is its own for one agent — its account, its
settings, the memory it writes by itself — apart from the conversation memory
the engine keeps for it (:mod:`memory`).

A home per agent and per runtime, ``<root>/<agent>/<kind>/``: an agent's login
is not another agent's, and a runtime's files are not another runtime's.
Nothing of the engine's goes in a home; the runtime's process owns it, so under
confinement it is the one directory beside the conversation's memory that the
process may write. Made on first use, for the owner alone.
"""

from pathlib import Path

HOME_MODE = 0o700


def runtime_home(root: Path, agent: str, kind: str) -> Path:
    """The home of ``agent``'s processes on the runtime ``kind`` names,
    created with its parents if need be."""
    home = root / agent / kind
    home.mkdir(parents=True, exist_ok=True, mode=HOME_MODE)
    home.chmod(HOME_MODE)
    return home
