"""
Canned reports. Each one is a function returning rows (dicts) for a fixed set
of columns, so the page, the Excel export and the PDF all come from the same
data. Rows may carry "row_state" (ok / warn / bad) and "row_url" (link for the
first column).
"""

from dataclasses import dataclass, field

REPORTS = {}


@dataclass
class Column:
    key: str
    label: str
    kind: str = "text"  # text, long, date, int, num, money, bytes, pct, state
    width: int = 18      # Excel column width, in characters


@dataclass
class Report:
    slug: str
    title: str
    group: str
    description: str
    columns: list
    build: callable
    date_range: bool = False
    scoped: bool = False  # inventory: only devices seen lately unless asked for all
    type_filter: bool = False  # inventory: chips to narrow it to one asset type
    search: bool = False  # a search box: params["q"], matches highlighted in "long" columns
    summary: callable = None  # rows -> dict for a block above the table (reports/_<slug>_summary.html)
    note: str = ""
    flagged_label: str = "flagged"
    extra: dict = field(default_factory=dict)

    @property
    def has_state(self):
        return any(c.kind == "state" for c in self.columns)


def report(**meta):
    def register(build):
        REPORTS[meta["slug"]] = Report(build=build, **meta)
        return build
    return register


def flagged(rows):
    return sum(1 for r in rows if r.get("row_state") in ("warn", "bad"))
