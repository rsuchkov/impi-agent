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


BAR = "type: bar\ntitle: Revenue by quarter\nunit: USD k\nx: quarter\ny: revenue\nseries: region\n\nquarter,region,revenue\nQ1,North,120\nQ1,South,95\nQ2,North,140"


def test_a_chart_block_is_slacks_data_visualization_with_gaps_as_zero() -> None:
    (message,) = reply_messages(f"Numbers:\n```chart\n{BAR}\n```\nThat is all.")
    assert [b["type"] for b in message.blocks] == ["section", "data_visualization", "section"]
    chart = message.blocks[1]
    assert chart["title"] == "Revenue by quarter"
    assert chart["chart"]["axis_config"] == {"categories": ["Q1", "Q2"], "x_label": "quarter", "y_label": "revenue (USD k)"}
    assert chart["chart"]["series"] == [
        {"name": "North", "data": [{"label": "Q1", "value": 120.0}, {"label": "Q2", "value": 140.0}]},
        {"name": "South", "data": [{"label": "Q1", "value": 95.0}, {"label": "Q2", "value": 0.0}]},
    ]
    assert "| Q1 | North | 120 |" in message.text  # the notification's text carries the numbers
    (pie,) = reply_messages("```chart\ntype: pie\ntitle: Share\n\nmode,count\nWalk,24\nBike,0\nDrive,22\n```")
    assert pie.blocks[0]["chart"] == {"type": "pie", "segments": [{"label": "Walk", "value": 24.0}, {"label": "Drive", "value": 22.0}]}


def test_a_chart_slack_does_not_draw_is_its_title_and_a_table() -> None:
    (message,) = reply_messages("```chart\ntype: radar\ntitle: Skills\n\nskill,score\nA,1\nB,2\n```")
    assert [b["type"] for b in message.blocks] == ["section", "table"]
    assert message.blocks[0]["text"]["text"] == "*Skills*"
    (broken,) = reply_messages("```chart\nnonsense\n```")
    assert [b["type"] for b in broken.blocks] == ["section", "table"]
    assert broken.blocks[0]["text"]["text"] == "_chart not drawn: E_UNKNOWN_TYPE_"
    wide = "type: bar\n\nx,y\n" + "\n".join(f"c{i},{i}" for i in range(21))
    (many,) = reply_messages(f"```chart\n{wide}\n```")
    assert [b["type"] for b in many.blocks] == ["table"]  # 21 categories: more than Slack draws
    long_labels = "type: bar\ntitle: " + "t" * 60 + "\n\nx,y\n" + "a" * 30 + ",1\nb,2"
    (cut,) = reply_messages(f"```chart\n{long_labels}\n```")
    chart = cut.blocks[0]
    assert len(chart["title"]) == 50 and chart["title"].endswith("…")
    assert chart["chart"]["axis_config"]["categories"][0] == "a" * 19 + "…"


def test_at_most_two_charts_go_in_one_message() -> None:
    one = "```chart\ntype: pie\n\nk,v\na,1\n```"
    messages = reply_messages("\n\n".join([one, one, one]))
    assert [sum(1 for b in m.blocks if b["type"] == "data_visualization") for m in messages] == [2, 1]
