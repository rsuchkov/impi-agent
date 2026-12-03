"""An agent's reply as Slack messages of blocks.

Prose goes as mrkdwn sections (converted as before), a Markdown table as a
``table`` block with rich text cells, and the whole is packed into as few
messages as Slack's limits allow: fifty blocks, three thousand characters a
section, ten thousand characters of tables a message. A table past what a
block may hold (a hundred rows, twenty columns, the characters) goes the old
way, flattened into a list, so nothing is lost for being large.
"""

from dataclasses import dataclass
from typing import Any

from crucible.gateways.slack.formatter import markdown_to_mrkdwn
from crucible.gateways.slack.rich_text import rich_text_cell
from crucible.markdown import Fence, Piece, Prose, Table, split_markdown, table_markdown

# How a reply is posted: as blocks (tables and charts drawn by Slack), or as
# the text alone, the way it was before blocks — kept for a deployment that
# meets a rendering fault in blocks and wants the old look back meanwhile.
REPLY_BLOCKS = "blocks"
REPLY_TEXT = "text"
REPLY_FORMATS = (REPLY_BLOCKS, REPLY_TEXT)

BLOCKS_MAX = 50  # blocks in one message
SECTION_MAX = 3000  # characters of mrkdwn in one section
TABLE_ROWS_MAX = 100
TABLE_COLUMNS_MAX = 20
TABLE_CHARS_MAX = 10_000  # characters across every table of one message
TEXT_MAX = 4000  # the plain fallback a notification shows


@dataclass(frozen=True)
class Post:
    """One ``chat.postMessage``: its blocks, and the text a notification or
    an old client shows instead."""

    blocks: tuple[dict[str, Any], ...]
    text: str


@dataclass(frozen=True)
class _Block:
    block: dict[str, Any]
    text: str  # what it says, plainly
    table_chars: int = 0


def reply_messages(markdown: str) -> list[Post]:
    """The reply as messages of blocks, in order."""
    blocks = [block for piece in _joined(split_markdown(markdown)) for block in _blocks_of(piece)]
    messages: list[Post] = []
    current: list[_Block] = []
    chars = 0
    for block in blocks:
        if current and (len(current) >= BLOCKS_MAX or chars + block.table_chars > TABLE_CHARS_MAX):
            messages.append(_message(current))
            current, chars = [], 0
        current.append(block)
        chars += block.table_chars
    if current:
        messages.append(_message(current))
    return messages


def table_block(table: Table) -> dict[str, Any] | None:
    """The table as Slack's block, None when it is more than a block holds."""
    if table.width > TABLE_COLUMNS_MAX or len(table.rows) + 1 > TABLE_ROWS_MAX or _table_chars(table) > TABLE_CHARS_MAX:
        return None
    rows = [[rich_text_cell(cell, bold=True) for cell in table.header]]
    rows += [[rich_text_cell(cell) for cell in row] for row in table.rows]
    settings = [{"align": table.alignment(c), "is_wrapped": True} for c in range(table.width)]
    return {"type": "table", "rows": rows, "column_settings": settings}


def _joined(pieces: list[Piece]) -> list[Piece]:
    """Prose and fences side by side are one piece of prose: a fence renders
    inside a mrkdwn section as it does in a text message."""
    out: list[Piece] = []
    for piece in pieces:
        if isinstance(piece, (Prose, Fence)) and out and isinstance(out[-1], Prose):
            out[-1] = Prose(f"{out[-1].text}\n{piece.text}")
        elif isinstance(piece, Fence):
            out.append(Prose(piece.text))
        else:
            out.append(piece)
    return out


def _blocks_of(piece: Piece) -> list[_Block]:
    if isinstance(piece, Table):
        block = table_block(piece)
        if block is not None:
            return [_Block(block, table_markdown(piece), table_chars=_table_chars(piece))]
        return _sections(markdown_to_mrkdwn(table_markdown(piece)))  # too big for a block: a list, as before
    text = piece.text if isinstance(piece, Prose) else ""
    if not text.strip():
        return []
    return _sections(markdown_to_mrkdwn(text))


def _sections(mrkdwn: str) -> list[_Block]:
    pieces: list[str] = []
    current = ""
    for line in mrkdwn.split("\n"):
        if current and len(current) + 1 + len(line) > SECTION_MAX:
            pieces.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
        while len(current) > SECTION_MAX:
            pieces.append(current[:SECTION_MAX])
            current = current[SECTION_MAX:]
    pieces.append(current)
    return [
        _Block({"type": "section", "text": {"type": "mrkdwn", "text": piece}}, piece)
        for piece in pieces if piece.strip()
    ]


def _message(blocks: list[_Block]) -> Post:
    text = "\n\n".join(block.text for block in blocks)
    if len(text) > TEXT_MAX:
        text = text[: TEXT_MAX - 1].rstrip() + "…"
    return Post(tuple(block.block for block in blocks), text)


def _table_chars(table: Table) -> int:
    return sum(len(cell) for cell in table.header) + sum(len(cell) for row in table.rows for cell in row)
