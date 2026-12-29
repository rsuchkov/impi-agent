# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Where a runtime keeps what is its own for one agent — its account, its
settings, the memory it writes by itself — apart from the conversation memory
the engine keeps for it (:mod:`memory`).

A home per agent and per runtime, ``<root>/<agent>/<kind>/``: an agent's login
is not another agent's, and a runtime's files are not another runtime's.
Nothing of the engine's goes in a home but settings a runtime takes only from
a file there; the runtime's process owns it, so under
confinement it is the one directory beside the conversation's memory that the
process may write. Made on first use, for the owner alone.

Beside the home, for a runtime that takes an agent's skills, or the agent
itself, as files, the engine keeps that kit: ``<root>/<agent>/<kind>-skills/``,
the engine's to write and the process's to read — a kit may carry more
than skills (a runtime's own hooks, say), so what the runtime loads from it
must be the engine's alone, and under confinement it is not writable.
"""

import logging
import shutil
from collections.abc import Sequence
from pathlib import Path

from crucible.private_files import private_dir

logger = logging.getLogger(__name__)

HOME_MODE = 0o700
SKILLS_KIT_SUFFIX = "-skills"


def runtime_home(root: Path, agent: str, kind: str) -> Path:
    """The home of ``agent``'s processes on the runtime ``kind`` names,
    created with its parents if need be."""
    home = root / agent / kind
    home.mkdir(parents=True, exist_ok=True, mode=HOME_MODE)
    home.chmod(HOME_MODE)
    return home


def skills_kit(root: Path, agent: str, kind: str) -> Path:
    """Where the engine lays ``agent``'s skills out for the runtime ``kind``
    names: beside the home, created for the owner alone. A link planted in
    its place is refused — the engine would be writing wherever it points."""
    return private_dir(root / agent / f"{kind}{SKILLS_KIT_SUFFIX}")


def keep_only(directory: Path, names: Sequence[str]) -> None:
    """Remove from ``directory`` every entry but the plain files or directories
    named — a link by any name goes too, unlinked, not followed."""
    for entry in directory.iterdir():
        if entry.name in names and not entry.is_symlink():
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def link_skills(skills_dir: Path, skills: Sequence[str]) -> None:
    """``skills_dir`` holds a link per skill in ``skills`` and nothing else:
    links left from an earlier profile go, and so does anything that is not
    a link the engine would make — the directory is the engine's, and a
    runtime loads what it finds there. A ``skills_dir`` that is itself a link
    is refused for the same reason the kit is."""
    if skills_dir.is_symlink():
        raise OSError(f"{skills_dir} is a symbolic link; not writing through it")
    skills_dir.mkdir(parents=True, exist_ok=True)
    wanted = {Path(skill).name: Path(skill) for skill in skills}
    if len(wanted) != len(skills):
        logger.warning("skills share a directory name; only one of each name is linked: %s", sorted(wanted))
    for entry in skills_dir.iterdir():
        if entry.is_symlink():
            if entry.name not in wanted or entry.readlink() != wanted[entry.name]:
                entry.unlink()
        elif entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    for name, target in wanted.items():
        link = skills_dir / name
        if not link.exists() and not link.is_symlink():
            link.symlink_to(target, target_is_directory=True)
