# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pi's own files, ready before its first process starts.

The runtime's agent directory holds the credential and the models store, and a
process reads them on every turn. The runtime creates both when they are
missing — but a confined process may only read that directory and make the
lock directory beside each file, so a missing one fails every turn (EACCES),
as does a directory on a read-only root (EROFS). The application makes them
here, once, before anything is confined.
"""

import logging
import os
import shutil
from pathlib import Path

from crucible.runtimes.pi.auth_file import AUTH_FILE, MODELS_FILE, MODELS_STORE_FILE

logger = logging.getLogger(__name__)

# What the runtime keeps in its agent directory and reads on every turn. Empty
# is what it reads as "nothing yet" — and what a check for a login (a file
# with something in it) still reads as none.
RUNTIME_AGENT_DIR_FILES = (AUTH_FILE, MODELS_STORE_FILE)


def prepare_runtime_agent_dir(agent_dir: Path) -> bool:
    """Create the runtime's stores in ``agent_dir`` (empty, 0600) where they
    are missing; one that exists is left as it is. False, and an ERROR naming
    the directory, when the runtime could not take its locks there."""
    try:
        agent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in RUNTIME_AGENT_DIR_FILES:
            _create_empty(agent_dir / name)
    except OSError as exc:
        problem = exc.strerror or str(exc)
    else:
        if os.access(agent_dir, os.W_OK):
            return True
        problem = "not writable"
    logger.error(
        "the runtime's agent directory %s: %s. The runtime locks its credential there "
        "before every model call, so every turn will fail; point PI_CODING_AGENT_DIR "
        "at a writable directory",
        agent_dir, problem,
    )
    return False


def provide_model_definitions(agent_dir: Path, source: Path) -> bool:
    """Copy ``source`` to the runtime's ``models.json`` when the agent directory
    has none. One that exists is left alone — an operator may have edited it.
    True when the copy was made."""
    target = agent_dir / MODELS_FILE
    if target.exists():
        return False
    if not source.is_file():
        logger.warning("no model definitions at %s to copy into %s", source, agent_dir)
        return False
    try:
        shutil.copyfile(source, target)
        target.chmod(0o600)
    except OSError as exc:
        logger.error("could not copy %s into %s: %s", source, agent_dir, exc.strerror or exc)
        return False
    logger.info("copied the model definitions from %s into %s", source, agent_dir)
    return True


def _create_empty(path: Path) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return
    os.close(fd)
