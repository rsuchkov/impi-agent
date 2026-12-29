# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The installed package a program on PATH comes from.

A runtime distributed as a package (npm, here) keeps its version and its
sibling packages beside its entry point. A driver that needs them — a login
refreshed by the runtime's own code, a companion binary the same package
brings — finds them from the program's name alone, so a deployment names one
thing (the program) and the driver works the rest out.
"""

import json
import shutil
from pathlib import Path


def installed_package_dir(program: str) -> Path | None:
    """The package directory the ``program`` on PATH runs from: the first
    directory above its real entry point that holds a ``package.json``. None
    when the program is not on PATH or not installed as a package."""
    found = shutil.which(program)
    if not found:
        return None
    return next((p for p in Path(found).resolve().parents if (p / "package.json").is_file()), None)


def installed_package_version(program: str) -> str:
    """The version the package's manifest names; "" when the program is not
    installed as a package or the manifest says none."""
    package = installed_package_dir(program)
    if package is None:
        return ""
    try:
        data = json.loads((package / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("version") or "") if isinstance(data, dict) else ""
