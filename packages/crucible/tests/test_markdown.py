# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Markdown told apart into prose, fences and tables (``crucible.markdown``)."""

from crucible.markdown import (
    ALIGN_CENTER,
    ALIGN_LEFT,
    ALIGN_RIGHT,
    Fence,
    Prose,
    Table,
    split_markdown,
    table_markdown,
)


def test_prose_tables_and_fences_come_apart_in_order() -> None:
    text = (
        "Intro line\n\n| Name | Count |\n|:-----|------:|\n| Foo | 13 |\n| Bar | 2 |\n\n"
        "```python\nx = '|'\n```\nAfter"
    )
    pieces = split_markdown(text)
    assert pieces == [
        Prose("Intro line\n"),
        Table(("Name", "Count"), (("Foo", "13"), ("Bar", "2")), (ALIGN_LEFT, ALIGN_RIGHT)),
        Prose(""),
        Fence("```python\nx = '|'\n```", lang="python"),
        Prose("After"),
    ]
    assert pieces[3].body == "x = '|'"  # type: ignore[union-attr]


def test_a_tables_rows_are_as_wide_as_its_header_and_cells_keep_their_pipes() -> None:
    text = "| A | B | C |\n|---|:-:|---|\n| 1 | `a|b` | <https://x.io/a|b c> | extra |\n| only |"
    (table,) = split_markdown(text)
    assert isinstance(table, Table)
    assert table.align == (ALIGN_LEFT, ALIGN_CENTER, ALIGN_LEFT)
    assert table.rows == (("1", "`a|b`", "<https://x.io/a|b c>"), ("only", "", ""))
    assert table.alignment(5) == ALIGN_LEFT  # a column past the marks aligns left


def test_a_pipe_in_prose_is_not_a_table_and_an_unclosed_fence_runs_to_the_end() -> None:
    assert split_markdown("a | b | c") == [Prose("a | b | c")]
    assert split_markdown("| no separator |\n| under it |") == [Prose("| no separator |\n| under it |")]
    assert split_markdown("text\n```\nopen") == [Prose("text"), Fence("```\nopen")]
    assert split_markdown("```\nopen").__getitem__(0).body == "open"  # type: ignore[union-attr]


def test_a_table_goes_back_to_markdown_with_its_alignment() -> None:
    table = Table(("Name", "Count"), (("Fo|o", "13"),), (ALIGN_LEFT, ALIGN_RIGHT))
    assert table_markdown(table) == "| Name | Count |\n| --- | ---: |\n| Fo\\|o | 13 |"
    (again,) = split_markdown(table_markdown(table))
    assert again == table
