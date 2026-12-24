import re
from decimal import Decimal

from django import template
from django.contrib.humanize.templatetags.humanize import intcomma
from django.template.defaultfilters import date as date_filter, filesizeformat, linebreaksbr
from django.utils.html import escape
from django.utils.safestring import mark_safe

from reports.export import STATE_TEXT

register = template.Library()


@register.filter
def sortkey(row, col):
    """What the browser sorts this cell by: the raw value, dates as ISO, blanks empty."""
    value = row.get(col.key)
    if value is None or value == "":
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    return str(value)[:200]


@register.filter
def cell(row, col):
    """Format one value for the page or the PDF by the column's kind."""
    value = row.get(col.key)
    if value is None or value == "":
        return "—"
    if col.kind == "state":
        return STATE_TEXT.get(value, value)
    if col.kind == "date":
        return date_filter(value, "M j, Y")
    if col.kind == "bytes":
        return filesizeformat(value)
    if col.kind == "money":
        return f"${intcomma(round(value))}"
    if col.kind == "pct":
        return f"{value:g}%"
    if col.kind == "long":
        return highlight(value, row.get("highlight"))
    if col.kind == "int":
        return f"{value:,}" if col.key not in ("id",) else str(value)
    return value


def highlight(text, words):
    """Plain text -> HTML: escaped, line breaks as <br>, and the search words in <mark>.
    Matching happens on the raw text, so "AT&T" or "O'Brien" highlight too."""
    text = str(text or "").replace("\r\n", "\n")
    out, pos = [], 0
    if words:
        pattern = re.compile("|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)), re.I)
        for m in pattern.finditer(text):
            out += [escape(text[pos:m.start()]), "<mark>", escape(m.group(0)), "</mark>"]
            pos = m.end()
    out.append(escape(text[pos:]))
    return mark_safe("".join(out).replace("\n", "<br>"))
