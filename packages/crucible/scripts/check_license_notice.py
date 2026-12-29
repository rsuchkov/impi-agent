#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Every source file carries the licence notice.

The library is under the Mozilla Public License 2.0, whose terms follow the
file: a file taken out of the tree and put into another program stays under
them, and the three lines at its head (the licence's Exhibit A) are how its
next reader learns that. A file without them is a file somebody may take for
unlicensed, or for theirs.

The rule, over ``src``, ``tests`` and ``scripts``: a Python, TypeScript or
JavaScript file that is not empty has the notice in its first lines — after a
``#!`` line, before anything else. ``--fix`` writes it where it is missing.

Run by ``make lint``.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TREES = ("src", "tests", "scripts")

NOTICE = (
    "This Source Code Form is subject to the terms of the Mozilla Public",
    "License, v. 2.0. If a copy of the MPL was not distributed with this",
    "file, You can obtain one at https://mozilla.org/MPL/2.0/.",
)
# A file's kind -> how it writes a comment line.
COMMENT_PREFIX = {".py": "# ", ".ts": "// ", ".mjs": "// "}
SKIPPED = frozenset({"__pycache__", "node_modules"})


def sources() -> list[Path]:
    return sorted(
        path
        for tree in TREES
        for path in (ROOT / tree).rglob("*")
        if path.suffix in COMMENT_PREFIX and path.is_file() and not SKIPPED & set(path.parts)
    )


def notice_of(path: Path) -> str:
    return "".join(f"{COMMENT_PREFIX[path.suffix]}{line}\n" for line in NOTICE)


def has_notice(path: Path, text: str) -> bool:
    return notice_of(path) in "".join(text.splitlines(keepends=True)[:5])


def with_notice(path: Path, text: str) -> str:
    """The file with the notice at its head: under a ``#!`` line where there
    is one, a blank line between it and what the file had."""
    shebang = ""
    if text.startswith("#!"):
        shebang, _, text = text.partition("\n")
        shebang += "\n"
    return f"{shebang}{notice_of(path)}\n{text.lstrip('\n')}"


def main(argv: list[str]) -> int:
    if argv not in ([], ["--fix"]):
        print("usage: check_license_notice.py [--fix]")
        return 2
    fix = bool(argv)
    missing = []
    for path in sources():
        text = path.read_text(encoding="utf-8")
        if not text.strip() or has_notice(path, text):
            continue
        missing.append(path)
        if fix:
            path.write_text(with_notice(path, text), encoding="utf-8")
    for path in missing:
        print(f"{path.relative_to(ROOT)}: {'the licence notice written' if fix else 'no licence notice at its head'}")
    if missing and not fix:
        print(f"check-license-notice: {len(missing)} file(s) without it — scripts/check_license_notice.py --fix")
        return 1
    print(f"check-license-notice OK ({len(sources())} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
