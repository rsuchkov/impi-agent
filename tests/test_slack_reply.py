"""A reply as Slack messages of blocks (``crucible.gateways.slack.reply``)."""

from crucible.gateways.slack.reply import (
    BLOCKS_MAX,
    SECTION_MAX,
    TABLE_CHARS_MAX,
    reply_messages,
    table_block,
)
from crucible.markdown import Table


def test_prose_is_a_section_and_a_table_a_table_block_in_one_message() -> None:
    text = "**Totals** for today:\n\n| Name | Count |\n|------|------:|\n| Foo | 13 |\n\nThat is all."
    (message,) = reply_messages(text)
    kinds = [b["type"] for b in message.blocks]
    assert kinds == ["section", "table", "section"]
    assert message.blocks[0]["text"] == {"type": "mrkdwn", "text": "*Totals* for today:\n"}
    table = message.blocks[1]
    assert table["column_settings"] == [{"align": "left", "is_wrapped": True}, {"align": "right", "is_wrapped": True}]
    header, row = table["rows"]
    assert header[0]["elements"][0]["elements"] == [{"type": "text", "text": "Name", "style": {"bold": True}}]
    assert row[1]["elements"][0]["elements"] == [{"type": "text", "text": "13"}]
    # The plain text a notification shows carries the table as Markdown.
    assert "| Foo | 13 |" in message.text and message.text.startswith("*Totals* for today:")


def test_fences_stay_in_the_prose_section() -> None:
    (message,) = reply_messages("Run:\n```sh\nls | wc\n```\ndone")
    assert [b["type"] for b in message.blocks] == ["section"]
    assert message.blocks[0]["text"]["text"] == "Run:\n```sh\nls | wc\n```\ndone"


def test_a_table_past_a_block_is_flattened_as_before() -> None:
    wide = Table(tuple(f"c{i}" for i in range(21)), (tuple("x" for _ in range(21)),))
    assert table_block(wide) is None
    tall = Table(("A",), tuple((str(i),) for i in range(100)))
    assert table_block(tall) is None
    rows = "\n".join(f"| {i} | r{i} |" for i in range(100))
    (message,) = reply_messages(f"| N | Name |\n|---|---|\n{rows}")
    assert [b["type"] for b in message.blocks] == ["section"]  # the list, as the text path renders it
    assert "1. *r1*\n" in message.blocks[0]["text"]["text"]


def test_long_prose_splits_into_sections_and_many_blocks_into_messages() -> None:
    paragraphs = "\n".join(f"line {i} " + "x" * 100 for i in range(200))
    messages = reply_messages(paragraphs)
    assert all(len(b["text"]["text"]) <= SECTION_MAX for m in messages for b in m.blocks)
    assert sum(len(m.blocks) for m in messages) > 1
    many = "\n\n".join(f"| A |\n|---|\n| {i} |" for i in range(60))
    messages = reply_messages(many)
    assert all(len(m.blocks) <= BLOCKS_MAX for m in messages) and len(messages) == 2
    big = "| A |\n|---|\n" + "\n".join(f"| {'y' * 100} |" for i in range(99))
    two = reply_messages(f"{big}\n\n{big}")  # two tables of ~9 900 characters: one a message
    assert len(two) == 2 and all(sum(1 for b in m.blocks if b["type"] == "table") == 1 for m in two)
    assert TABLE_CHARS_MAX == 10_000
