# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Markdown as a gateway reads it: prose, fenced code and tables, told apart.

An agent writes plain Markdown for every gateway; a gateway that renders some
constructs natively — a table as a table block, a fenced chart as a chart —
splits the text here first and renders each piece its own way, the prose
through its usual conversion. The split is line-based and forgiving: a table
is a header row, a separator row and the rows under them; a fence runs to its
closing fence or to the end; everything else is prose, kept as written.
"""

import re
from dataclasses import dataclass

ALIGN_LEFT = "left"
ALIGN_CENTER = "center"
ALIGN_RIGHT = "right"

_FENCE_RE = re.compile(r"^\s*```([\w-]*)\s*$")
# Tokens a cell may hold a pipe in without it being a column break: Slack's
# <url|text>, a mention, and inline code.
_ANGLE_TOKEN_RE = re.compile(r"<[^>]*>")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


@dataclass(frozen=True)
class Prose:
    text: str


@dataclass(frozen=True)
class Fence:
    """A fenced code block, fences included, as written; ``lang`` is the word
    after the opening fence ("" when none)."""

    text: str
    lang: str = ""

    @property
    def body(self) -> str:
        """The lines between the fences."""
        lines = self.text.split("\n")
        inner = lines[1:-1] if len(lines) > 1 and _FENCE_RE.match(lines[-1]) else lines[1:]
        return "\n".join(inner)


@dataclass(frozen=True)
class Table:
    """A GFM table: the header, the rows (each as wide as the header — short
    rows padded, long ones cut) and each column's alignment (``ALIGN_*``)."""

    header: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    align: tuple[str, ...] = ()

    @property
    def width(self) -> int:
        return len(self.header)

    def alignment(self, column: int) -> str:
        return self.align[column] if column < len(self.align) else ALIGN_LEFT


Piece = Prose | Fence | Table


def split_markdown(text: str) -> list[Piece]:
    """The text as pieces in order: prose, fences and tables. Neighbouring
    prose lines are one piece; a table or a fence ends it."""
    pieces: list[Piece] = []
    prose: list[str] = []
    lines = text.split("\n")
    i = 0

    def flush() -> None:
        if prose:
            pieces.append(Prose("\n".join(prose)))
            prose.clear()

    while i < len(lines):
        line = lines[i]
        opened = _FENCE_RE.match(line)
        if opened:
            flush()
            j = i + 1
            while j < len(lines) and not _FENCE_RE.match(lines[j]):
                j += 1
            end = j + 1 if j < len(lines) else j  # an unclosed fence runs to the end
            pieces.append(Fence("\n".join(lines[i:end]), lang=opened.group(1)))
            i = end
            continue
        if _is_row(line) and i + 1 < len(lines) and _is_separator(lines[i + 1]):
            flush()
            header = _split_row(line)
            align = _alignment(lines[i + 1], len(header))
            j = i + 2
            rows: list[tuple[str, ...]] = []
            while j < len(lines) and _is_row(lines[j]):
                rows.append(_as_wide(_split_row(lines[j]), len(header)))
                j += 1
            pieces.append(Table(tuple(header), tuple(rows), align))
            i = j
            continue
        prose.append(line)
        i += 1
    flush()
    return pieces


def table_markdown(table: Table) -> str:
    """The table back as GFM, for a gateway that renders Markdown itself."""
    marks = {ALIGN_LEFT: "---", ALIGN_CENTER: ":---:", ALIGN_RIGHT: "---:"}
    rows = [table.header, tuple(marks[table.alignment(c)] for c in range(table.width)), *table.rows]
    return "\n".join("| " + " | ".join(cell.replace("|", "\\|") if r != 1 else cell for cell in row) + " |" for r, row in enumerate(rows))


def _is_row(line: str) -> bool:
    return line.lstrip().startswith("|")


def _is_separator(line: str) -> bool:
    cleaned = line.strip().lstrip("|").rstrip("|").strip()
    return bool(cleaned) and "-" in cleaned and all(c in "-:| \t" for c in cleaned)


def _alignment(separator: str, width: int) -> tuple[str, ...]:
    marks = [m.strip() for m in separator.strip().removeprefix("|").removesuffix("|").split("|")]
    out = []
    for mark in marks[:width]:
        if mark.startswith(":") and mark.endswith(":"):
            out.append(ALIGN_CENTER)
        elif mark.endswith(":"):
            out.append(ALIGN_RIGHT)
        else:
            out.append(ALIGN_LEFT)
    return tuple(out)


def _split_row(line: str) -> list[str]:
    # The placeholders below are control bytes; a model's text has no business
    # carrying them, and one that does would index past the stash.
    cleaned = line.strip().removeprefix("|").removesuffix("|").replace("\x00", "").replace("\x01", "")
    tokens: list[str] = []

    def stash(match: re.Match[str]) -> str:
        tokens.append(match.group(0))
        return f"\x00{len(tokens) - 1}\x00"

    masked = _INLINE_CODE_RE.sub(stash, _ANGLE_TOKEN_RE.sub(stash, cleaned)).replace("\\|", "\x01")
    cells = [re.sub("\x00(\\d+)\x00", lambda m: tokens[int(m.group(1))], cell.strip()) for cell in masked.split("|")]
    return [cell.replace("\x01", "|") for cell in cells]


def _as_wide(cells: list[str], width: int) -> tuple[str, ...]:
    """The row at the header's width: padded with empty cells, or cut."""
    return tuple((cells + [""] * width)[:width])
