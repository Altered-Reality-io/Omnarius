"""
The custom report builder: a whitelist of fields per source, a fixed set of
operators per field kind, and a spec (JSON) that picks filters, columns and a
sort. Nothing here takes SQL or arbitrary lookups from the browser; unknown
fields and operators are dropped. Vault data, device files and agent tokens
are simply not in the field lists.
"""

import math
from dataclasses import dataclass
from datetime import date, timedelta

from django.db.models import F, Prefetch, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date as _parse_date

from inventory.models import AssetType, CustomField, Device, DeviceStatus, Site, SoftwareInstall
from tickets.models import Category, Comment, Ticket

from .definitions import latest_comment
from .registry import Column

MAX_ROWS = 5000


@dataclass
class Field:
    key: str
    label: str
    kind: str              # text, choice, int, num, date, datetime, bool, bytes, long
    path: str = ""         # ORM lookup for filtering/sorting; "" = column only
    get: callable = None   # value for a row; default follows `path`
    choices: callable = None
    width: int = 18
    nullable: bool = True
    json: bool = False     # a key in a JSONField (custom fields): dates are compared as ISO strings

    @property
    def filterable(self):
        return bool(self.path)

    def value(self, obj):
        if self.get:
            return self.get(obj)
        for part in self.path.split("__"):
            obj = getattr(obj, part, None) if obj is not None else None
        return obj

    @property
    def column_kind(self):
        return {"choice": "text", "datetime": "date", "bool": "text"}.get(self.kind, self.kind)


def parse_date(text):
    """A date, or None for text that isn't one, including well-formed impossible days
    (2026-02-30) that Django's parse_date raises on."""
    try:
        return _parse_date(text)
    except ValueError:
        return None


def local_date(value):
    return timezone.localdate(value) if value else None


def yes_no(value):
    return None if value is None else ("Yes" if value else "No")


def techs():
    """Today's techs, then anyone else tickets are still assigned to (someone who left):
    a saved "Assignee is" report keeps meaning that person after their account is closed."""
    from accounts.models import User
    from tickets.views import techs as _techs
    current = [(str(u.pk), str(u)) for u in _techs()]
    known = {pk for pk, _ in current}
    former = (User.objects.filter(pk__in=Ticket.objects.exclude(assignee=None).values("assignee"))
              .exclude(pk__in=[int(pk) for pk in known]).order_by("first_name", "username"))
    return current + [(str(u.pk), f"{u} (former)") for u in former]


def categories():
    return [(str(c.pk), c.name) for c in Category.objects.all()]


def device_types():
    return [(n, n) for n in AssetType.objects.values_list("name", flat=True)]


def days_open(t):
    return ((t.closed_at or timezone.now()) - t.created_at).days


TICKET_FIELDS = [
    Field("id", "Ticket #", "int", "id", width=10, nullable=False),
    Field("summary", "Summary", "text", "summary", width=40),
    Field("description", "Description", "long", "description", width=50),
    Field("status", "Status", "choice", "status", get=lambda t: t.get_status_display(),
          choices=lambda: list(Ticket.Status.choices), width=11, nullable=False),
    Field("priority", "Priority", "choice", "priority", get=lambda t: t.get_priority_display(),
          choices=lambda: [(str(v), l) for v, l in Ticket.Priority.choices], width=10, nullable=False),
    Field("category", "Category", "choice", "category", get=lambda t: t.category and t.category.name,
          choices=categories, width=20),
    Field("assignee", "Assignee", "choice", "assignee", get=lambda t: t.assignee and str(t.assignee),
          choices=techs, width=20),
    Field("requester", "Requester", "text", "requester__display_name", get=lambda t: t.requester and str(t.requester),
          width=22),
    Field("requester_email", "Requester email", "text", "requester__email", width=26),
    Field("source", "Source", "choice", "source", get=lambda t: t.get_source_display(),
          choices=lambda: list(Ticket.Source.choices), width=14, nullable=False),
    Field("created", "Created", "datetime", "created_at", get=lambda t: local_date(t.created_at), width=13),
    Field("closed", "Closed", "datetime", "closed_at", get=lambda t: local_date(t.closed_at), width=13),
    Field("updated", "Last updated", "datetime", "updated_at", get=lambda t: local_date(t.updated_at), width=13),
    Field("days_open", "Days open", "int", get=days_open, width=10),
    Field("parent", "Parent ticket #", "int", "parent__id", get=lambda t: t.parent_id, width=12),
    Field("is_subticket", "Is a sub-ticket", "bool", "parent__isnull", get=lambda t: yes_no(t.parent_id is not None),
          width=10, nullable=False),
    Field("latest_comment", "Latest comment", "long", get=latest_comment, width=60),
]

DEVICE_FIELDS = [
    Field("hostname", "Hostname", "text", "hostname", width=22, nullable=False),
    Field("device_type", "Type", "choice", "asset_type__name", get=lambda d: d.asset_type and d.asset_type.name,
          choices=device_types, width=14),
    Field("manufacturer", "Manufacturer", "text", "manufacturer", width=16),
    Field("model", "Model", "text", "model", width=24),
    Field("serial_number", "Serial", "text", "serial_number", width=16),
    Field("asset_tag", "Asset tag", "text", "asset_tag", width=14),
    Field("os_name", "OS", "text", "os_name", width=26),
    Field("os_version", "OS version", "text", "os_version", width=14),
    Field("cpu", "CPU", "text", "cpu", width=30),
    Field("memory_gb", "Memory (GB)", "num", "memory_mb", get=lambda d: d.memory_mb and round(d.memory_mb / 1024, 1),
          width=11),
    Field("ip_address", "IP address", "text", "ip_address", width=15),
    Field("mac_address", "MAC address", "text", "mac_address", width=18),
    Field("domain", "Domain", "text", "domain", width=16),
    Field("current_user", "Last user", "text", "current_user", width=22),
    Field("primary_user", "Primary user", "text", "primary_user__display_name",
          get=lambda d: d.primary_user and str(d.primary_user), width=22),
    Field("site", "Location", "choice", "site__name", get=lambda d: d.site and d.site.name,
          choices=lambda: [(n, n) for n in Site.objects.values_list("name", flat=True)], width=14),
    Field("location", "Where exactly", "text", "location", width=18),
    Field("purchase_date", "Purchased", "date", "purchase_date", width=13),
    Field("purchase_price", "Price", "num", "purchase_price", width=10),
    Field("warranty_expires", "Warranty ends", "date", "warranty_expires", width=13),
    Field("status", "Status", "choice", "status__name", get=lambda d: d.status and d.status.name,
          choices=lambda: [(n, n) for n in DeviceStatus.objects.values_list("name", flat=True)], width=16),
    Field("purchase_order", "Purchase order", "text", "purchase_order", width=14),
    Field("bios_version", "BIOS", "text", "bios_version", width=14),
    Field("last_seen", "Last seen", "datetime", "last_seen_at", get=lambda d: local_date(d.last_seen_at), width=13),
    Field("last_boot", "Last boot", "datetime", "last_boot_at", get=lambda d: local_date(d.last_boot_at), width=13),
    Field("is_virtual", "Virtual", "bool", "is_virtual", get=lambda d: yes_no(d.is_virtual), width=9, nullable=False),
    Field("retired", "Retired", "bool", "retired", get=lambda d: yes_no(d.retired), width=9, nullable=False),
    Field("retired_at", "Retired on", "date", "retired_at", width=13),
    Field("retired_notes", "Retired notes", "text", "retired_notes", width=24),
]


def _device(field, label=None, key=None):
    """A device field, reached from a software install."""
    f = next(x for x in DEVICE_FIELDS if x.key == field)
    getter = f.get
    return Field(key or f"device_{f.key}", label or f"Device {f.label.lower()}", f.kind,
                 f"device__{f.path}" if f.path else "", get=(lambda i: getter(i.device)) if getter else None,
                 choices=f.choices, width=f.width, nullable=f.nullable)


SOFTWARE_FIELDS = [
    Field("software", "Software", "text", "software__name", width=34, nullable=False),
    Field("vendor", "Vendor", "text", "software__vendor", width=22),
    Field("version", "Version", "text", "version", width=16),
    Field("install_date", "Installed", "date", "install_date", width=13),
    Field("install_location", "Location on disk", "text", "install_location", width=30),
    _device("hostname", "Computer", "hostname"),
    _device("device_type", "Computer type"),
    _device("os_name", "OS", "os_name"),
    _device("current_user", "Last user", "current_user"),
    _device("last_seen", "Computer last seen"),
    _device("retired", "Computer retired"),
]


def custom_value(cf, value):
    if value is None:
        return None
    if cf.kind == CustomField.Kind.YESNO:
        return yes_no(bool(value))
    if cf.kind == CustomField.Kind.DATE:
        return parse_date(value) if isinstance(value, str) else None
    return value


def custom_device_fields():
    """One report field per custom field, read from Device.custom."""
    kinds = {"text": "text", "number": "num", "date": "date", "choice": "choice", "yesno": "bool"}
    return [
        Field(f"cf_{cf.key}", cf.name, kinds[cf.kind], f"custom__{cf.key}", json=True, width=16,
              get=lambda d, cf=cf: custom_value(cf, (d.custom or {}).get(cf.key)),
              choices=(lambda cf=cf: [(o, o) for o in cf.options]) if cf.kind == CustomField.Kind.CHOICE else None)
        for cf in CustomField.objects.all()
    ]


def ticket_queryset(columns):
    qs = Ticket.objects.select_related("category", "assignee", "requester")
    if "latest_comment" in columns:
        qs = qs.prefetch_related(Prefetch("comments", queryset=Comment.objects.only("ticket_id", "body", "kind", "created_at")))
    return qs


SOURCES = {
    "tickets": {
        "label": "Tickets", "fields": TICKET_FIELDS, "queryset": ticket_queryset,
        "url": lambda t: reverse("ticket", args=[t.pk]),
        "default": {"filters": [{"field": "created", "op": "last_quarter"}],
                    "columns": ["id", "summary", "status", "assignee", "created", "closed"], "sort": "created"},
    },
    "devices": {
        "label": "Assets", "fields": lambda: DEVICE_FIELDS + custom_device_fields(),
        "queryset": lambda columns: Device.objects.select_related("primary_user", "status", "asset_type", "site"),
        "url": lambda d: reverse("device", args=[d.pk]),
        "default": {"filters": [{"field": "retired", "op": "false"}],
                    "columns": ["hostname", "device_type", "model", "os_name", "current_user", "last_seen"],
                    "sort": "hostname"},
    },
    "software": {
        "label": "Installed software", "fields": SOFTWARE_FIELDS,
        "queryset": lambda columns: SoftwareInstall.objects.select_related("software", "device", "device__primary_user",
                                                                    "device__asset_type"),
        "url": lambda i: reverse("device", args=[i.device_id]),
        "default": {"filters": [{"field": "software", "op": "contains", "value": ""},
                                {"field": "device_retired", "op": "false"}],
                    "columns": ["software", "version", "hostname", "current_user", "device_last_seen"],
                    "sort": "software"},
    },
}

# Operators per kind: (key, label, how many values: 0 / 1 / 2 / "n" for a number of days)
TEXT_OPS = [("contains", "contains", 1), ("not_contains", "doesn't contain", 1), ("is", "is", 1),
            ("is_not", "is not", 1), ("starts", "starts with", 1), ("empty", "is empty", 0),
            ("not_empty", "is not empty", 0)]
CHOICE_OPS = [("is", "is", 1), ("is_not", "is not", 1), ("empty", "is empty", 0), ("not_empty", "is set", 0)]
NUMBER_OPS = [("eq", "=", 1), ("ne", "≠", 1), ("gt", ">", 1), ("lt", "<", 1), ("between", "between", 2),
              ("empty", "is empty", 0), ("not_empty", "is set", 0)]
DATE_OPS = [("between", "between", 2), ("after", "on or after", 1), ("before", "before", 1),
            ("last_days", "in the last N days", "n"), ("older_days", "more than N days ago", "n"),
            ("this_quarter", "this quarter", 0), ("last_quarter", "last quarter", 0),
            ("this_year", "this year", 0), ("last_year", "last year", 0),
            ("empty", "is empty", 0), ("not_empty", "is set", 0)]
BOOL_OPS = [("true", "is yes", 0), ("false", "is no", 0)]
OPS = {"text": TEXT_OPS, "long": TEXT_OPS, "choice": CHOICE_OPS, "int": NUMBER_OPS, "num": NUMBER_OPS,
       "bytes": NUMBER_OPS, "date": DATE_OPS, "datetime": DATE_OPS, "bool": BOOL_OPS}


def source_fields(src):
    fields = src["fields"]
    return fields() if callable(fields) else fields


def fields_for(source):
    return {f.key: f for f in source_fields(SOURCES[source])}


def quarter_start(d):
    return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)


MAX_DAYS = 365 * 100


def _days(value):
    """A day count from the form: 0 to a century (more would overflow a date)."""
    return max(0, min(int(value), MAX_DAYS))


def date_range(op, value=None, value2=None, today=None):
    """(start, end) inclusive for the relative and absolute date operators."""
    today = today or timezone.localdate()
    if op == "this_quarter":
        start = quarter_start(today)
        return start, (quarter_start(start + timedelta(days=95)) - timedelta(days=1))
    if op == "last_quarter":
        end = quarter_start(today) - timedelta(days=1)
        return quarter_start(end), end
    if op == "this_year":
        return date(today.year, 1, 1), date(today.year, 12, 31)
    if op == "last_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if op == "last_days":
        return today - timedelta(days=_days(value)), today
    if op == "older_days":
        return None, today - timedelta(days=_days(value) + 1)
    if op == "between":
        return parse_date(value or ""), parse_date(value2 or "")
    if op == "after":
        return parse_date(value or ""), None
    if op == "before":
        d = parse_date(value or "")
        return None, d - timedelta(days=1) if d else None
    return None, None


def condition(field, op, value, value2):
    """One filter as a Q, or None if it doesn't make sense (it is then skipped)."""
    path = field.path
    if op == "empty":
        q = Q(**{f"{path}__isnull": True})
        # Text columns store "nothing" as ""; foreign keys and numbers as NULL.
        if field.kind in ("text", "long") and not path.endswith("ip_address"):
            q |= Q(**{path: ""})
        return q
    if op == "not_empty":
        return ~condition(field, "empty", value, value2)
    if field.kind == "bool":
        truth = op == "true"
        if path.endswith("__isnull"):  # "is a sub-ticket" = parent is not null
            truth = not truth
        return Q(**{path: truth})
    if field.kind in ("text", "long"):
        if value in (None, ""):
            return None
        lookups = {"contains": "icontains", "not_contains": "icontains", "is": "iexact", "is_not": "iexact",
                   "starts": "istartswith"}
        if op not in lookups:
            return None
        q = Q(**{f"{path}__{lookups[op]}": value})
        return ~q if op in ("not_contains", "is_not") else q
    if field.kind == "choice":
        if value in (None, "") or op not in ("is", "is_not"):
            return None
        if field.choices and str(value) not in {str(v) for v, _ in field.choices()}:
            # A saved choice that's gone (a deleted category, say) matches nothing: dropping
            # the filter would quietly widen the report to everything.
            return Q(pk__in=[])
        q = Q(**{path: value})
        return ~q if op == "is_not" else q
    if field.kind in ("int", "num", "bytes"):
        try:
            number = float(value)
            number2 = float(value2) if op == "between" else None
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(n) and abs(n) < 1e15 for n in (number, number2) if n is not None):
            return None
        if field.key == "memory_gb":  # stored in MB
            number, number2 = number * 1024, number2 * 1024 if number2 is not None else None
        if op == "between":
            return Q(**{f"{path}__gte": number, f"{path}__lte": number2})
        lookup = {"eq": "exact", "ne": "exact", "gt": "gt", "lt": "lt"}.get(op)
        if not lookup:
            return None
        q = Q(**{f"{path}__{lookup}": number})
        return ~q if op == "ne" else q
    if field.kind in ("date", "datetime"):
        try:
            start, end = date_range(op, value, value2)
        except (TypeError, ValueError, OverflowError):  # e.g. "before 0001-01-01"
            return None
        if start is None and end is None:
            return None
        prefix = f"{path}__date" if field.kind == "datetime" else path
        if field.json:  # stored as "YYYY-MM-DD", which sorts like the date
            start, end = start and start.isoformat(), end and end.isoformat()
        q = Q()
        if start:
            q &= Q(**{f"{prefix}__gte": start})
        if end:
            q &= Q(**{f"{prefix}__lte": end})
        return q
    return None


MAX_FILTERS = 30


def clean_spec(spec):
    """Drop anything the builder doesn't know about; fill in defaults."""
    spec = spec if isinstance(spec, dict) else {}
    source = spec.get("source") if isinstance(spec.get("source"), str) and spec["source"] in SOURCES else "tickets"
    fields = fields_for(source)
    filters = []
    raw = spec.get("filters")
    for f in (raw if isinstance(raw, list) else [])[:MAX_FILTERS]:
        if not isinstance(f, dict) or not isinstance(f.get("field"), str) or f["field"] not in fields:
            continue
        field = fields[f["field"]]
        if not field.filterable or f.get("op") not in [o[0] for o in OPS[field.kind]]:
            continue
        filters.append({"field": f["field"], "op": f["op"], "value": str(f.get("value") or "")[:200],
                        "value2": str(f.get("value2") or "")[:200]})
    raw = spec.get("columns")
    columns = [c for c in (raw if isinstance(raw, list) else []) if isinstance(c, str) and c in fields][:30]
    if not columns:
        columns = SOURCES[source]["default"]["columns"]
    sort = spec.get("sort")
    sort = sort if isinstance(sort, str) and sort in fields and fields[sort].filterable else ""
    return {"source": source, "match": "any" if spec.get("match") == "any" else "all", "filters": filters,
            "columns": columns, "sort": sort, "desc": bool(spec.get("desc"))}


def default_spec(source):
    return clean_spec({"source": source, **SOURCES[source]["default"]})


def run(spec):
    """(columns, rows, truncated) for a spec."""
    spec = clean_spec(spec)
    source = SOURCES[spec["source"]]
    fields = fields_for(spec["source"])
    qs = source["queryset"](spec["columns"])
    parts = [condition(fields[f["field"]], f["op"], f["value"], f["value2"]) for f in spec["filters"]]
    parts = [p for p in parts if p is not None]
    if parts:
        combined = parts[0]
        for p in parts[1:]:
            combined = combined | p if spec["match"] == "any" else combined & p
        qs = qs.filter(combined)
    if spec["sort"]:
        path = F(fields[spec["sort"]].path.removesuffix("__isnull"))
        # Blanks last either way (Postgres puts NULLs first when sorting descending).
        qs = qs.order_by(path.desc(nulls_last=True) if spec["desc"] else path.asc(nulls_last=True), "pk")
    else:
        qs = qs.order_by("pk")
    objects = list(qs.distinct()[:MAX_ROWS + 1])
    truncated = len(objects) > MAX_ROWS
    columns = [Column(k, fields[k].label, fields[k].column_kind, fields[k].width) for k in spec["columns"]]
    rows = []
    for obj in objects[:MAX_ROWS]:
        row = {k: fields[k].value(obj) for k in spec["columns"]}
        row["row_url"] = source["url"](obj)
        rows.append(row)
    return columns, rows, truncated


def describe(spec):
    """The filters in words, for the PDF/Excel subtitle and the report card."""
    spec = clean_spec(spec)
    fields = fields_for(spec["source"])
    parts = []
    for f in spec["filters"]:
        field = fields[f["field"]]
        op_label = next(label for key, label, _ in OPS[field.kind] if key == f["op"])
        value = f["value"]
        if field.choices and value:
            value = dict(field.choices()).get(value, value)
        if field.kind in ("date", "datetime") and f["op"] in ("this_quarter", "last_quarter", "this_year", "last_year"):
            start, end = date_range(f["op"])
            value = f"({start:%b %-d} – {end:%b %-d, %Y})"
        elif f["op"] == "between":
            value = f"{value} and {f['value2']}"
        elif f["op"] in ("last_days", "older_days"):
            op_label, value = op_label.replace("N", value), ""
        parts.append(" ".join(x for x in (field.label, op_label, value) if x))
    joiner = " or " if spec["match"] == "any" else " · "
    return SOURCES[spec["source"]]["label"] + (": " + joiner.join(parts) if parts else "")


def builder_meta():
    """Everything the builder's JavaScript needs to draw its dropdowns."""
    return {
        key: {
            "label": src["label"],
            "default": default_spec(key),
            "fields": [{"key": f.key, "label": f.label, "kind": f.kind, "filterable": f.filterable,
                        "choices": f.choices() if f.choices else None} for f in source_fields(src)],
        }
        for key, src in SOURCES.items()
    } | {"_ops": {kind: [{"key": k, "label": l, "values": n} for k, l, n in ops] for kind, ops in OPS.items()}}
