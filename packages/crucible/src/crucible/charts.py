# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A chart written in Markdown, as a gateway reads it.

An agent that wants to show numbers as a chart writes a markvis 2 block — a
fenced ``chart`` (or ``markvis``, ``vis``) block: header fields, one ``key:
value`` a line (``type`` required; ``title``, ``x``, ``y``, ``series``,
``unit``, ``layout``…), a blank line, then the data as CSV or as a GFM table
with a header row; several series in long form, one row per x and series
value. A gateway that can draw it does; one that cannot, or a block that is
not a chart, shows the numbers as a table with the one word of why — the
numbers are never lost. The reading here is the spec's subset a gateway
needs; what a gateway draws is its own.
"""

import csv
import io
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from crucible.markdown import Fence, Table, split_markdown, table_markdown

CHART_FENCES = frozenset({"chart", "markvis", "vis"})
CHART_TYPES = frozenset({
    "bar", "line", "area", "scatter", "pie", "hist", "heatmap", "funnel", "waterfall", "radar", "gauge",
    "sankey", "treemap", "dumbbell", "bullet", "boxplot", "calendar",
})
LAYOUT_GROUPED = "grouped"
LAYOUTS = frozenset({LAYOUT_GROUPED, "stacked", "percent"})

_HEADER_RE = re.compile(r"^([A-Za-z][\w-]*):\s*(.*)$")


class ChartError(ValueError):
    """The block is not a chart the spec describes: ``code`` is the spec's
    error word (``E_UNKNOWN_TYPE``…), and the rows read so far, when any, are
    kept for the table that stands in for the chart."""

    def __init__(self, code: str, detail: str = "", *, table: Table | None = None) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.table = table


@dataclass(frozen=True)
class Chart:
    """One chart: its type, the fields, and the data as read — ``columns`` in
    header order, ``rows`` as strings. ``x``/``y``/``series`` name columns."""

    type: str
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    x: str
    y: str
    series: str = ""
    title: str = ""
    unit: str = ""
    layout: str = LAYOUT_GROUPED
    fields: Mapping[str, str] = field(default_factory=dict)

    def column(self, name: str) -> int:
        return self.columns.index(name)

    @property
    def categories(self) -> tuple[str, ...]:
        """The x values, each once, in the order first seen."""
        at = self.column(self.x)
        return tuple(dict.fromkeys(row[at] for row in self.rows))

    @property
    def series_names(self) -> tuple[str, ...]:
        """The series, each once, in the order first seen; the y column's name
        when the chart has one series."""
        if not self.series:
            return (self.y,)
        at = self.column(self.series)
        return tuple(dict.fromkeys(row[at] for row in self.rows))

    def values(self) -> dict[str, dict[str, float]]:
        """``{series: {category: value}}``; a cell that is not a number is a
        gap (absent)."""
        out: dict[str, dict[str, float]] = {name: {} for name in self.series_names}
        x_at, y_at = self.column(self.x), self.column(self.y)
        s_at = self.column(self.series) if self.series else None
        for row in self.rows:
            name = row[s_at] if s_at is not None else self.y
            number = _number(row[y_at])
            if number is not None:
                out.setdefault(name, {})[row[x_at]] = number
        return out

    def as_table(self) -> Table:
        return Table(self.columns, self.rows)


def parse_chart(body: str) -> Chart:
    """The chart a fence's body describes. Raises ``ChartError``."""
    lines = body.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    if not any(line.strip() for line in lines):
        raise ChartError("E_EMPTY_FENCE")
    fields: dict[str, str] = {}
    i = 0
    while i < len(lines) and lines[i].strip():
        match = _HEADER_RE.match(lines[i].strip())
        if not match or lines[i].lstrip().startswith(("|", "{", "[")):
            break
        fields[match.group(1).lower()] = match.group(2).strip()
        i += 1
    data_lines = [line for line in lines[i:] if line.strip()]
    if "type" not in fields:
        raise ChartError("E_UNKNOWN_TYPE", "no type field")
    type_ = fields["type"].lower()
    if type_ not in CHART_TYPES:
        raise ChartError("E_UNKNOWN_TYPE", type_)
    if fields.get("markvis", "2").strip() != "2":
        raise ChartError("E_BAD_VERSION", fields["markvis"])
    if not data_lines:
        raise ChartError("E_EMPTY_DATA")
    if data_lines[0].lstrip().startswith(("{", "[")):
        raise ChartError("E_JSON_DATA")
    columns, rows = _read_data(data_lines)
    table = Table(columns, rows)
    if len(set(columns)) != len(columns):
        raise ChartError("E_DUP_COLUMN", table=table)
    if not rows:
        raise ChartError("E_EMPTY_DATA", table=table)
    numeric = [c for c in columns if all(_number(row[columns.index(c)]) is not None for row in rows)]
    x = fields.get("x") or next((c for c in columns if c not in numeric), columns[0])
    y = fields.get("y") or next((c for c in numeric if c != x), "")
    series = fields.get("series", "")
    for name in (x, y, series):
        if name and name not in columns:
            raise ChartError("E_UNKNOWN_FIELD", name, table=table)
    if not y:
        raise ChartError("E_UNKNOWN_FIELD", "no measure column", table=table)
    layout = fields.get("layout", LAYOUT_GROUPED).lower() or LAYOUT_GROUPED
    if layout not in LAYOUTS:
        raise ChartError("E_UNKNOWN_FIELD", f"layout {layout}", table=table)
    y_at = columns.index(y)
    for row in rows:
        if row[y_at].strip() and _number(row[y_at]) is None:
            raise ChartError("E_BAD_NUMBER", f"{row[y_at]!r} in {y}", table=table)
    return Chart(
        type=type_, columns=columns, rows=rows, x=x, y=y, series=series,
        title=fields.get("title", ""), unit=fields.get("unit", ""), layout=layout, fields=fields,
    )


def chart_table(chart: Chart | ChartError, fence: Fence) -> Table:
    """The numbers as a table, for a gateway that does not draw this chart or
    a block that is not one: the chart's data, else the rows the error kept,
    else the fence's lines as one column."""
    if isinstance(chart, Chart):
        return chart.as_table()
    if chart.table is not None:
        return chart.table
    return Table(("chart",), tuple((line,) for line in fence.body.split("\n") if line.strip()))


def chart_heading(chart: Chart | ChartError) -> str:
    """What stands above the table that stands in for the chart: its title in
    bold, or for a block that is not a chart the word of why; "" for a chart
    with no title."""
    if isinstance(chart, ChartError):
        return f"_chart not drawn: {chart.code}_"
    return f"**{chart.title}**" if chart.title else ""


def chart_markdown(chart: Chart | ChartError, fence: Fence) -> str:
    """The chart as Markdown a gateway renders itself: its heading, then the
    table of its numbers."""
    head = chart_heading(chart)
    table = table_markdown(chart_table(chart, fence))
    return f"{head}\n\n{table}" if head else table


def replace_charts(text: str, render: Callable[[Chart | ChartError, Fence], str] = chart_markdown) -> str:
    """The text with every chart fence rendered by ``render``; everything
    else as written."""
    out: list[str] = []
    for piece in split_markdown(text):
        if isinstance(piece, Fence) and piece.lang.lower() in CHART_FENCES:
            try:
                chart: Chart | ChartError = parse_chart(piece.body)
            except ChartError as exc:
                chart = exc
            out.append(render(chart, piece))
        elif isinstance(piece, Table):
            out.append(table_markdown(piece))
        else:
            out.append(piece.text)
    return "\n".join(out)


def _read_data(lines: list[str]) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    if lines[0].lstrip().startswith("|"):
        pieces = split_markdown("\n".join(lines))
        tables = [p for p in pieces if isinstance(p, Table)]
        if not tables:
            raise ChartError("E_MISSING_HEADER")
        return tables[0].header, tables[0].rows
    try:
        reader = list(csv.reader(io.StringIO("\n".join(lines))))
    except csv.Error as exc:
        raise ChartError("E_BAD_DATA", str(exc)) from exc
    if not reader:
        raise ChartError("E_MISSING_HEADER")
    header = tuple(cell.strip() for cell in reader[0])
    if len(header) < 2 or any(_number(cell) is not None for cell in header):
        raise ChartError("E_MISSING_HEADER")
    rows = []
    for row in reader[1:]:
        cells = tuple(cell.strip() for cell in row)
        if len(cells) != len(header):
            raise ChartError("E_EXTRA_COLUMN", table=Table(header, tuple(rows)))
        rows.append(cells)
    return header, tuple(rows)


def _number(text: str) -> float | None:
    cleaned = text.strip().replace(",", "").rstrip("%")
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if value == value and value not in (float("inf"), float("-inf")) else None
