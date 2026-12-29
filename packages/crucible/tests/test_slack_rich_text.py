# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Inline Markdown as Slack rich text (``crucible.gateways.slack.rich_text``)."""

from crucible.gateways.slack.rich_text import rich_text_cell, rich_text_elements


def test_styles_links_and_mentions_become_elements_and_the_rest_stays_text() -> None:
    assert rich_text_elements("see **bold**, *it* and `x_y` at [docs](https://d.io/a) by <@U0123ABCD>") == [
        {"type": "text", "text": "see "},
        {"type": "text", "text": "bold", "style": {"bold": True}},
        {"type": "text", "text": ", "},
        {"type": "text", "text": "it", "style": {"italic": True}},
        {"type": "text", "text": " and "},
        {"type": "text", "text": "x_y", "style": {"code": True}},
        {"type": "text", "text": " at "},
        {"type": "link", "url": "https://d.io/a", "text": "docs"},
        {"type": "text", "text": " by "},
        {"type": "user", "user_id": "U0123ABCD"},
    ]
    assert rich_text_elements("<https://x.io/a|b c> and <https://y.io>") == [
        {"type": "link", "url": "https://x.io/a", "text": "b c"},
        {"type": "text", "text": " and "},
        {"type": "link", "url": "https://y.io"},
    ]
    assert rich_text_elements("snake_case_name stays") == [{"type": "text", "text": "snake_case_name stays"}]
    assert rich_text_elements("~~gone~~") == [{"type": "text", "text": "gone", "style": {"strike": True}}]
    assert rich_text_elements("") == [{"type": "text", "text": " "}]  # a cell is never empty
    # A link is http(s) or mailto, a mention a Slack id; anything else stays the text it was.
    assert rich_text_elements("[x](docs/a.md) [y](javascript:alert) [m](mailto:a@b.c) <@HELLO>") == [
        {"type": "text", "text": "[x](docs/a.md)"},
        {"type": "text", "text": " "},
        {"type": "text", "text": "[y](javascript:alert)"},
        {"type": "text", "text": " "},
        {"type": "link", "url": "mailto:a@b.c", "text": "m"},
        {"type": "text", "text": " "},
        {"type": "text", "text": "<@HELLO>"},
    ]


def test_a_header_cell_is_bold_throughout() -> None:
    cell = rich_text_cell("Name `id`", bold=True)
    assert cell["type"] == "rich_text"
    (section,) = cell["elements"]
    assert section == {"type": "rich_text_section", "elements": [
        {"type": "text", "text": "Name ", "style": {"bold": True}},
        {"type": "text", "text": "id", "style": {"code": True, "bold": True}},
    ]}
