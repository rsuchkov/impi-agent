# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A chart written in Markdown (``crucible.charts``): markvis 2 read, and the
table that stands in where it is not drawn."""

import pytest

from crucible.charts import (
    Chart,
    ChartError,
    chart_heading,
    chart_markdown,
    chart_table,
    parse_chart,
    replace_charts,
)
from crucible.markdown import Fence, Table

BAR = "markvis: 2\ntype: bar\ntitle: North led both quarters\nunit: USD k\nx: quarter\ny: revenue\nseries: region\n\nquarter,region,revenue\nQ1,North,120\nQ1,South,95\nQ2,North,140\nQ2,South,110"


def test_a_markvis_block_is_read_with_its_fields_and_long_form_series() -> None:
    chart = parse_chart(BAR)
    assert (chart.type, chart.title, chart.unit, chart.x, chart.y, chart.series) == ("bar", "North led both quarters", "USD k", "quarter", "revenue", "region")
    assert chart.categories == ("Q1", "Q2") and chart.series_names == ("North", "South")
    assert chart.values() == {"North": {"Q1": 120.0, "Q2": 140.0}, "South": {"Q1": 95.0, "Q2": 110.0}}
    assert chart.as_table() == Table(("quarter", "region", "revenue"), (("Q1", "North", "120"), ("Q1", "South", "95"), ("Q2", "North", "140"), ("Q2", "South", "110")))


def test_the_data_may_be_a_gfm_table_and_x_and_y_are_inferred() -> None:
    chart = parse_chart("type: pie\n\n| mode | count |\n|---|---|\n| Walk | 24 |\n| Bike | 11 |")
    assert (chart.x, chart.y, chart.series_names, chart.categories) == ("mode", "count", ("count",), ("Walk", "Bike"))
    assert chart.values() == {"count": {"Walk": 24.0, "Bike": 11.0}}
    assert chart.layout == "grouped"
    gap = parse_chart("type: line\nx: week\ny: n\n\nweek,n\nW1,3\nW2,\nW3,5")
    assert gap.values() == {"n": {"W1": 3.0, "W3": 5.0}}  # an empty cell is a gap


def test_what_is_not_a_chart_says_why_and_keeps_the_rows_it_read() -> None:
    for body, code in [
        ("", "E_EMPTY_FENCE"), ("x: a\n\na,b\n1,2", "E_UNKNOWN_TYPE"), ("type: donut\n\na,b\n1,2", "E_UNKNOWN_TYPE"),
        ("markvis: 1\ntype: bar\n\na,b\n1,2", "E_BAD_VERSION"), ("type: bar", "E_EMPTY_DATA"),
        ("type: bar\n\n{\"a\": 1}", "E_JSON_DATA"), ("type: bar\n\na,a\n1,2", "E_DUP_COLUMN"),
        ("type: bar\nx: nope\n\na,b\n1,2", "E_UNKNOWN_FIELD"), ("type: bar\ny: b\n\na,b\nx,many", "E_BAD_NUMBER"), ("type: bar\n\na,b\nx,many", "E_UNKNOWN_FIELD"),
        ("type: bar\n\na,b\n1,2,3", "E_EXTRA_COLUMN"), ("type: bar\nlayout: wild\n\na,b\nx,2", "E_UNKNOWN_FIELD"),
    ]:
        with pytest.raises(ChartError) as missed:
            parse_chart(body)
        assert missed.value.code == code, body
    with pytest.raises(ChartError) as missed:
        parse_chart("type: bar\nx: nope\n\na,b\nx,2")
    assert missed.value.table == Table(("a", "b"), (("x", "2"),))  # the rows read, kept
    with pytest.raises(ChartError) as missed:
        parse_chart("type: bar\n\n1,2\n3,4")  # numbers for a header: none
    assert missed.value.code == "E_MISSING_HEADER"
    with pytest.raises(ChartError) as missed:
        parse_chart("type: bar\n\na,b\n\"" + "x" * 200_000 + ",1")  # a field past the csv module's limit
    assert missed.value.code == "E_BAD_DATA"


def test_the_table_that_stands_in_for_a_chart() -> None:
    fence = Fence("```chart\n" + BAR + "\n```", lang="chart")
    chart = parse_chart(BAR)
    assert chart_markdown(chart, fence).startswith("**North led both quarters**\n\n| quarter | region | revenue |")
    assert chart_heading(chart) == "**North led both quarters**"
    assert chart_heading(parse_chart("type: bar\n\nk,v\na,1")) == ""
    broken = Fence("```chart\nnot a chart at all\n```", lang="chart")
    try:
        parse_chart(broken.body)
    except ChartError as exc:
        assert chart_table(exc, broken) == Table(("chart",), (("not a chart at all",),))
        assert chart_markdown(exc, broken).startswith("_chart not drawn: E_UNKNOWN_TYPE_\n\n| chart |")


def test_charts_in_a_text_are_replaced_and_the_rest_stays() -> None:
    text = f"Here:\n```chart\n{BAR}\n```\nand code\n```sh\nls\n```\n| a |\n|---|\n| 1 |"
    out = replace_charts(text)
    assert out.startswith("Here:\n**North led both quarters**\n\n| quarter | region | revenue |")
    assert "```sh\nls\n```" in out and out.endswith("| a |\n| --- |\n| 1 |")
    assert isinstance(parse_chart(BAR), Chart)
