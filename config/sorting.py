"""Click-to-sort for the paged lists (tickets, devices), done in the database so every
page agrees. Tables that show everything at once sort in the browser instead (app.js)."""
from django.db.models import F


def ordering(sort, columns, default):
    """
    sort is a column key, optionally with a leading "-" for descending.
    columns maps each key to the fields (or expressions) it orders by.
    Returns (the sort actually used, order_by expressions); blanks always go last.
    """
    sort = (sort or "").strip()
    if sort.lstrip("-") not in columns:
        sort = default
    desc = sort.startswith("-")
    exprs = []
    for field in columns[sort.lstrip("-")]:
        expr = F(field) if isinstance(field, str) else field
        exprs.append(expr.desc(nulls_last=True) if desc else expr.asc(nulls_last=True))
    return sort, exprs
