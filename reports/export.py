"""Excel and PDF versions of a report, from the same rows the page shows."""

import io
import re
from datetime import date

from django.template.loader import render_to_string
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

STATE_TEXT = {"ok": "OK", "warn": "Warning", "bad": "Problem", "unknown": "Unknown"}
STATE_FILL = {"warn": "FFF4D6", "bad": "FDE2E1"}
GB = 1024 ** 3


XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")  # Excel files can't hold these


def put(cell, value):
    """Set a cell. Text is always text: openpyxl turns any string starting with "=" into a
    formula, and ticket summaries, software names etc. come from email and agents."""
    if isinstance(value, str):
        value = XML_ILLEGAL.sub("", value)
    cell.value = value
    if isinstance(value, str) and cell.data_type == "f":
        cell.data_type = "s"
    return cell


def excel(report, rows, subtitle, summary=None):
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[][:*?/\\]", "-", report.title)[:31] or "Report"  # Excel forbids these in tab names
    put(ws["A1"], report.title)
    ws["A1"].font = Font(size=14, bold=True)
    put(ws["A2"], subtitle)
    ws["A2"].font = Font(italic=True, color="666666")

    header_row = 4
    for i, col in enumerate(report.columns, 1):
        cell = put(ws.cell(row=header_row, column=i), col.label + (" (GB)" if col.kind == "bytes" else ""))
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="3B3F5C")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = col.width

    for r, row in enumerate(rows, header_row + 1):
        fill = STATE_FILL.get(row.get("row_state")) if report.has_state else None
        for i, col in enumerate(report.columns, 1):
            value = row.get(col.key)
            cell = ws.cell(row=r, column=i)
            if col.kind == "state":
                value = STATE_TEXT.get(value, value)
            elif col.kind == "bytes" and value is not None:
                value = round(value / GB, 1)
                cell.number_format = "0.0"
            elif col.kind == "pct" and value is not None:
                cell.number_format = '0.0"%"'
            elif col.kind == "money" and value is not None:
                cell.number_format = '"$"#,##0.00'
            elif col.kind == "date" and value is not None:
                cell.number_format = "yyyy-mm-dd"
            put(cell, value)
            cell.alignment = Alignment(vertical="top", wrap_text=col.kind == "long")
            if fill:
                cell.fill = PatternFill("solid", fgColor=fill)

    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
    if rows:
        ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(report.columns))}{header_row + len(rows)}"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_rows = f"{header_row}:{header_row}"

    if summary and summary.get("buckets"):
        plan_sheet(wb.create_sheet("Replacement plan"), summary)

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def plan_sheet(ws, summary):
    for i, label in enumerate(("When", "Assets", "Estimated cost", "By type", "Without a price"), 1):
        cell = put(ws.cell(row=1, column=i), label)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="3B3F5C")
    for r, b in enumerate(summary["buckets"], 2):
        put(ws.cell(row=r, column=1), b["label"])
        put(ws.cell(row=r, column=2), b["count"])
        cost = ws.cell(row=r, column=3)
        put(cost, b["cost"] if b["priced"] else None)
        cost.number_format = '"$"#,##0'
        put(ws.cell(row=r, column=4), ", ".join(f"{n} {t}" for t, n in b["types"]))
        put(ws.cell(row=r, column=5), b["unpriced"] or None)
    if summary.get("unknown"):
        put(ws.cell(row=len(summary["buckets"]) + 3, column=1),
            f"{summary['unknown']} asset(s) have no purchase date and aren't counted.")
    put(ws.cell(row=len(summary["buckets"]) + 4, column=1),
        "Estimated cost: purchase prices, or the type's average where an asset has none.")
    for letter, width in zip("ABCDE", (14, 9, 16, 60, 15)):
        ws.column_dimensions[letter].width = width


def pdf(report, rows, subtitle, summary=None):
    from weasyprint import HTML  # heavy import, only when someone asks for a PDF

    html = render_to_string("reports/pdf.html", {
        "report": report, "rows": rows, "subtitle": subtitle, "generated": timezone.localtime(), "summary": summary,
        # The footer sits inside a CSS string, where HTML escaping doesn't help: a custom report's
        # name could end the string and add styles of its own.
        "footer": re.sub(r'[\x00-\x1f\x7f"\\<>]', " ", report.title),
    })
    return HTML(string=html, url_fetcher=no_fetching).write_pdf()


def no_fetching(url, *args, **kwargs):
    """The PDF needs nothing from outside, so it fetches nothing: no URLs, no local files."""
    raise ValueError(f"not fetched: {url[:80]}")


def filename(report, params, ext):
    if report.date_range:
        stamp = f"{params['start']:%Y-%m-%d}_to_{params['end']:%Y-%m-%d}"
    else:
        stamp = f"{date.today():%Y-%m-%d}"
    return f"{report.slug}_{stamp}.{ext}"
