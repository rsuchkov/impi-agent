#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Where runtime code lives, checked mechanically.

`crucible/runtimes/` holds a driver per runtime and, in `common/`, what every
driver shares. The import contracts say who may import whom; this check says
what the contracts cannot: whether code sits where it belongs.

1. **Drivers are strangers, and the shared core knows none of them.** A driver
   is any package under `runtimes/` other than `common`; none imports another,
   and `common` imports none. Derived from the directory, so a new driver is
   covered the day it appears, with no list to update here or in pyproject.toml.

2. **Neutral code does not hide in a driver.** A module inside a driver that
   imports nothing of its own driver and names its runtime nowhere is code that
   knows nothing of the runtime — the shared core's, kept in the wrong place.
   The memory layout once lived in the pi driver that way for a year, and only
   a second driver would have shown it. A heuristic: a module that imports a
   sibling, or says the runtime's name, passes — which a module mixing the two
   kinds of code also does; that one is for review ("does this function read
   anything of the driver's?").

Run by `make lint`. A finding prints the file and the rule; a module that is
genuinely the driver's although it looks neutral goes in ALLOWED below with the
reason, where it stays visible.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIMES = ROOT / "src" / "crucible" / "runtimes"
PACKAGE = "crucible.runtimes"
COMMON = "common"

# "<path relative to runtimes/>" -> the reason a reader deserves. Empty, and
# worth keeping that way.
ALLOWED: dict[str, str] = {}


def drivers() -> list[str]:
    return sorted(
        p.name for p in RUNTIMES.iterdir()
        if p.is_dir() and p.name != COMMON and not p.name.startswith("_") and (p / "__init__.py").is_file()
    )


def modules(package: str) -> list[Path]:
    return sorted(p for p in (RUNTIMES / package).rglob("*.py") if "__pycache__" not in p.parts)


def imported_packages(path: Path) -> set[str]:
    """The `runtimes/<x>` packages a module imports, by name."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
    prefix = PACKAGE + "."
    return {name[len(prefix):].split(".")[0] for name in names if name.startswith(prefix)}


def names_runtime(path: Path, driver: str) -> bool:
    """The module says its runtime's name — in a word, or as the driver's
    class prefix (`PiProfile`)."""
    word = re.compile(rf"\b{re.escape(driver)}\b|\b{re.escape(driver.capitalize())}[A-Z]\w*")
    return bool(word.search(path.read_text(encoding="utf-8")))


def violations() -> dict[str, str]:
    found: dict[str, str] = {}
    known = drivers()
    for path in modules(COMMON):
        foreign = imported_packages(path) & set(known)
        if foreign:
            found[relative(path)] = f"the shared core imports a driver ({', '.join(sorted(foreign))}) — it must know none"
    for driver in known:
        for path in modules(driver):
            imported = imported_packages(path)
            others = imported & (set(known) - {driver})
            if others:
                found[relative(path)] = f"driver {driver} imports driver {', '.join(sorted(others))} — drivers are strangers"
                continue
            if path.name == "__init__.py" or not path.stem.isidentifier():
                continue
            if driver not in imported and not names_runtime(path, driver):
                found[relative(path)] = (
                    f"imports nothing of the {driver} driver and never names it — neutral code "
                    f"in a driver belongs in runtimes/{COMMON}"
                )
    return found


def relative(path: Path) -> str:
    return path.relative_to(RUNTIMES).as_posix()


def main() -> int:
    found = violations()
    new = {where: why for where, why in found.items() if where not in ALLOWED}
    stale = sorted(set(ALLOWED) - set(found))
    for where, why in sorted(new.items()):
        print(f"✘ {where}: {why}", file=sys.stderr)
    for where in stale:
        print(f"✘ {where}: allowlisted, but does not offend any more — drop the entry", file=sys.stderr)
    if new or stale:
        print(
            f"\n{len(new) + len(stale)} runtime layout violation(s). See AGENTS.md "
            "(Development principles) and scripts/check_runtimes.py.",
            file=sys.stderr,
        )
        return 1
    print(f"check-runtimes OK ({len(drivers())} driver(s), {len(ALLOWED)} allowlisted)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
