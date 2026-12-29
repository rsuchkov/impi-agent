#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Two naming rules from AGENTS.md, checked mechanically.

Both are about words appearing in *text* — a string, a comment, a docstring —
which is why neither import-linter nor ruff can see them. They had been enforced
by review alone, and review had already let a few through.

1. **The library names no application.** `crucible` is reusable; an application's
   name in a message it emits, a file it writes or a path it creates makes it
   quietly not reusable. Enforced against the applications listed below — the
   ones built beside the library, whose words are the likeliest to leak in.

2. **The neutral layers name no runtime.** `pi` specifics belong in
   `runtimes/pi/` and the composition root; everything else in the library says
   "the runtime", and that applies to comments, docstrings and identifiers as
   much as to imports. The modules that legitimately know the runtime are
   listed below — its driver and the settings boundary that names its binary —
   and every other module is neutral by default, a new one included: the first
   version of this rule listed the neutral layers instead, and a new module at
   the package root fell outside the list and named the runtime in a class
   name. What the drivers share (`runtimes/common/`) is neutral like the rest.

Read in the package's sources of every kind — its Python, and a driver's
extension for its runtime (`.ts`, `.mjs`).

Run by `make lint`. A finding prints the file, the line and the rule; if a
violation is genuinely too expensive to fix right now, it goes in ALLOWED below
with the reason, where it stays visible instead of being forgotten.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIBRARY = ROOT / "src" / "crucible"

# The applications built on the library, and the tools they deploy, by the
# names of their packages. A new one is added here.
APPLICATIONS = ("impi", "runtime-relay", "ward", "wardline")

# The modules that may name the runtime: its driver, and the settings
# boundary. Everything else in the library is neutral, so a module added
# anywhere is covered without editing this file. The import contracts in
# pyproject.toml forbid `crucible.runtimes` to the same set, so the two halves
# of the rule — imports and words — agree.
RUNTIME_AWARE = (
    "config/runtime.py",  # the settings boundary — the runtime part of the settings alone: the knobs naming each runtime's program, `pi_bin`, `claude_acp_bin`, `codex_acp_bin`, `antigravity_bin`
    "runtimes/pi",
    "runtimes/acp",
)

# Escape hatch for a violation that is genuinely not worth the change it would
# cost: "<path>:<line>" -> the reason a reader deserves. Empty, and worth keeping
# that way — an entry stops the check from failing, so it is a decision to leave
# something broken, not a way to quiet the linter.
ALLOWED: dict[str, str] = {}


# The kinds of source the package holds: its Python, and a driver's extension
# for its runtime.
SOURCE_KINDS = frozenset({".py", ".ts", ".mjs"})
SKIPPED = frozenset({"__pycache__", "node_modules"})


def sources() -> list[Path]:
    return sorted(
        p for p in LIBRARY.rglob("*") if p.suffix in SOURCE_KINDS and p.is_file() and not SKIPPED & set(p.parts)
    )


def is_neutral(path: Path) -> bool:
    relative = path.relative_to(LIBRARY).as_posix()
    return not any(relative == aware or relative.startswith(aware + "/") for aware in RUNTIME_AWARE)


def violations() -> dict[str, str]:
    """Every offending line, as "<path>:<line>" -> what is wrong with it."""
    apps = APPLICATIONS
    # Bounded on both sides, and by more than \\b: an app called "ward" is a
    # substring of "forward" and "afterwards", and one called "impi" has to be
    # caught inside IMPI_VAULT, where \\b would not fire because "_" is a word
    # character. Case-insensitive, so an env var counts.
    app_pattern = re.compile(
        "(?<![A-Za-z0-9])(?:"
        + "|".join(re.escape(name) for name in apps)
        + ")(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    # Word-boundary, case-sensitive: `pi` the runtime, not "pip", "api" or
    # "mapping". Also catches the possessive, which is how it usually shows up,
    # and an identifier that carries a driver's prefix (`PiProfile`,
    # `AcpSession`, `ClaudeAdapter`) into a layer that should not know whose
    # profile it is. The protocol's name and the other runtimes' go the same
    # way, in any case ("ACP", "Codex"); "claude" the bare word stays, since a
    # model id and the skill format's origin are called that in neutral text.
    runtime_pattern = re.compile(
        r"\bpi\b|\bpi's\b|\bPi[A-Z]\w*|\b[Aa][Cc][Pp]\b|\b[Cc]odex\b|\bAcp[A-Z]\w*|\bClaude[A-Z]\w*|\bCodex[A-Z]\w*|\b[Aa]ntigravity\b|\bAntigravity[A-Z]\w*"
    )

    found: dict[str, str] = {}
    for path in sources():
        relative = path.relative_to(LIBRARY).as_posix()
        neutral = is_neutral(path)
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if app_pattern.search(line):
                found[f"{relative}:{number}"] = (
                    f"the library names an application ({', '.join(apps)}) — "
                    f"crucible must not know what it is running\n    {line.strip()}"
                )
            elif neutral and runtime_pattern.search(line):
                found[f"{relative}:{number}"] = (
                    'a neutral layer names a runtime — say "the runtime" here; '
                    f"the name belongs in its driver under runtimes/\n    {line.strip()}"
                )
    return found


def main() -> int:
    found = violations()
    new = {where: why for where, why in found.items() if where not in ALLOWED}
    # An allowlisted line that no longer offends — because it was fixed, or
    # because the code moved and the entry now shields something else — has
    # stopped meaning anything, and left alone it would re-open the hole it
    # was pointing at.
    stale = sorted(set(ALLOWED) - set(found))

    for where, why in sorted(new.items()):
        print(f"\u2718 {where}: {why}", file=sys.stderr)
    for where in stale:
        print(
            f"\u2718 {where}: allowlisted, but that line does not offend any more "
            "— drop the entry",
            file=sys.stderr,
        )
    if new or stale:
        print(
            f"\n{len(new) + len(stale)} naming violation(s). See AGENTS.md "
            "(Development principles) and scripts/check_names.py.",
            file=sys.stderr,
        )
        return 1
    print(f"check-names OK ({len(ALLOWED)} allowlisted)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
