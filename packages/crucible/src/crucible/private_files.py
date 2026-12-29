# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Files and directories only their owner can read.

What the engine keeps on disk is conversation memory, the inventory, the
manifest of an agent's tools, files people sent: none of it is for another
account on the same machine. The process's umask decides that by default, and a
default is what a development checkout, a bind mount or a shared volume
inherits without anyone choosing it. These two helpers choose it — 0700 for a
directory, 0600 for a file — and correct what an earlier version left wider.

A leaf: pure filesystem calls, imported by whatever writes.
"""

import contextlib
import os
import secrets
from pathlib import Path

DIR_MODE = 0o700
FILE_MODE = 0o600


def private_dir(path: Path) -> Path:
    """Create ``path`` (and its parents) and make it the owner's alone. The
    parents keep what they had: only the directory asked for is narrowed."""
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        # A volume an agent can write may hold a link planted where the engine
        # is about to put files; narrowing or writing through it would act on
        # whatever it points at.
        raise OSError(f"{path} is a symbolic link; not writing through it")
    _narrow(path, DIR_MODE)
    return path


def private_file(path: Path) -> Path:
    """Make sure ``path`` exists as a file only its owner can read, without
    touching its content — for a file something else is about to open."""
    descriptor = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, FILE_MODE)
    os.close(descriptor)
    _narrow(path, FILE_MODE)
    return path


def write_private(path: Path, text: str) -> Path:
    """Write ``text`` to a file only its owner can read — through the one
    descriptor the file was opened by, so a link planted at ``path`` between
    a check and a write is never written through."""
    descriptor = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, FILE_MODE)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        with contextlib.suppress(PermissionError):  # not ours to narrow: the write still says if it matters
            if (os.fstat(file.fileno()).st_mode & 0o777) != FILE_MODE:
                os.fchmod(file.fileno(), FILE_MODE)
        file.write(text)
    return path


def replace_private(path: Path, text: str) -> Path:
    """Put ``text`` at ``path``, for the owner alone, in one step: whoever
    reads it meanwhile has the old file or the new one, never a part of either.
    A link at ``path`` is replaced, not followed."""
    beside = path.with_name(f".{path.name}.{secrets.token_hex(6)}")
    try:
        write_private(beside, text)
        os.replace(beside, path)
    finally:
        beside.unlink(missing_ok=True)
    return path


def _narrow(path: Path, mode: int) -> None:
    # Not ours to change (another owner on a shared mount): leave it, the
    # write that follows will say so if it matters.
    with contextlib.suppress(PermissionError):
        if (path.stat().st_mode & 0o777) != mode:
            path.chmod(mode)
