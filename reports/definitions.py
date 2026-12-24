from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Prefetch, Q
from django.urls import reverse
from django.utils import timezone

from agents.models import Agent
from inventory.health import WEAR_BAD, WEAR_WARN, drive_rows, security_checks
from inventory.models import AssetType, Device, DeviceNote, Disk, SoftwareInstall
from tickets.models import Comment, Ticket

from . import lifecycle
from .registry import REPORTS, Column, report

STALE_DAYS = 30
ACTIVE_DAYS = 90  # "active" scope: an agent has reported within this many days
FREE_WARN, FREE_BAD, FREE_LIST = 15, 10, 20  # % free on a local drive


def computers(params=None):
    devices = Device.objects.filter(retired=False).filter(
        Q(asset_type__category=AssetType.Category.COMPUTER) | Q(os_name__istartswith="windows")
    ).select_related("asset_type", "site")
    if params and params.get("scope") == "active":
        devices = devices.filter(last_seen_at__gte=timezone.now() - timedelta(days=ACTIVE_DAYS))
    return devices


def device_url(device):
    return reverse("device", args=[device.pk])


def worst(states):
    return "bad" if "bad" in states else "warn" if "warn" in states else "ok" if states else "unknown"


# --- tickets ------------------------------------------------------------------

def latest_comment(ticket):
    """The newest thing a tech wrote: a reply or note, or the text Spiceworks
    kept with 'Ticket closed: ...'. Bare attachment placeholders don't count."""
    for c in sorted(ticket.comments.all(), key=lambda c: c.created_at, reverse=True):
        body = (c.body or "").replace("\r\n", "\n").strip()
        if c.kind == Comment.Kind.EVENT:
            if not body.startswith("Ticket closed:"):
                continue
            body = body.removeprefix("Ticket closed:").strip()
        if body and body.rstrip(":").lower() != "attachment":
            return body
    return ""


@report(
    slug="tickets-by-category", title="Tickets by category", group="Tickets",
    description="Every ticket in one category over a date range, with its latest comment and how long it "
                "was open: an audit trail (vulnerability scan follow-up, say).",
    date_range=True, flagged_label="still open",
    columns=[
        Column("summary", "Summary", width=40), Column("id", "Ticket #", "int", 10),
        Column("description", "Description", "long", 50), Column("latest_comment", "Latest Comment", "long", 60),
        Column("created", "Create Date", "date", 13), Column("closed", "Close Date", "date", 13),
        Column("days_open", "Days Open", "int", 11),
    ],
)
def tickets_by_category(params):
    tickets = (
        Ticket.objects.filter(created_at__date__range=(params["start"], params["end"]))
        .select_related("category")
        .prefetch_related(Prefetch("comments", queryset=Comment.objects.only("ticket_id", "body", "kind", "created_at")))
        .order_by("created_at", "pk")
    )
    if params.get("category"):
        tickets = tickets.filter(category=params["category"])
    now = timezone.now()
    rows = []
    for t in tickets:
        rows.append({
            "summary": t.summary, "id": t.pk, "description": t.description.replace("\r\n", "\n").strip(),
            "latest_comment": latest_comment(t),
            "created": timezone.localdate(t.created_at),
            "closed": timezone.localdate(t.closed_at) if t.closed_at else None,
            "days_open": ((t.closed_at or now) - t.created_at).days,
            "row_state": "ok" if t.status == Ticket.Status.CLOSED else "warn",
            "row_url": reverse("ticket", args=[t.pk]),
            "row_indent": bool(t.parent_id),
        })
    return rows


# --- inventory -----------------------------------------------------------------

@report(
    slug="os-support", scoped=True, title="Windows support status", group="Inventory",
    description="Computers on a Windows release that is out of support, or will be within 6 months.",
    flagged_label="out of support or ending soon",
    note="End dates come from Microsoft's lifecycle pages. Windows 11 Pro gets 24 months per release, "
         "Enterprise and Education 36.",
    columns=[
        Column("state", "Status", "state", 12), Column("hostname", "Computer", width=22),
        Column("type", "Type", width=12), Column("os", "Operating system", width=30),
        Column("release", "Release", width=22), Column("ends", "Support ends", "date", 14),
        Column("note", "Note", width=26), Column("user", "Last user", width=22), Column("seen", "Last seen", "date", 13),
    ],
)
def os_support(params):
    today = timezone.localdate()
    rows = []
    for d in computers(params).exclude(os_name=""):
        release, ends, note = lifecycle.support(d)
        state = "unknown" if ends is None else "bad" if ends < today else "warn" if ends < today + timedelta(days=182) else "ok"
        rows.append({
            "state": state, "hostname": d.hostname, "type": str(d.asset_type or ""), "os": d.os_name, "release": release,
            "ends": ends, "note": note, "user": d.current_user,
            "seen": timezone.localdate(d.last_seen_at) if d.last_seen_at else None,
            "row_state": state, "row_url": device_url(d),
        })
    order = {"bad": 0, "warn": 1, "unknown": 2, "ok": 3}
    return sorted(rows, key=lambda r: (order[r["state"]], r["ends"] or date.max, r["hostname"].lower()))


@report(
    slug="low-disk", scoped=True, title="Low disk space", group="Inventory",
    description=f"Local drives with under {FREE_LIST}% free.",
    flagged_label=f"under {FREE_WARN}% free",
    columns=[
        Column("state", "Status", "state", 12), Column("hostname", "Computer", width=22), Column("drive", "Drive", width=8),
        Column("label", "Label", width=18), Column("size", "Size", "bytes", 12), Column("free", "Free", "bytes", 12),
        Column("pct", "% free", "pct", 10), Column("user", "Last user", width=22), Column("seen", "Last seen", "date", 13),
    ],
)
def low_disk(params):
    disks = (Disk.objects.filter(device__in=computers(params), size_bytes__gte=4 * 1024 ** 3, free_bytes__isnull=False)
             .exclude(volume_name__icontains="network").exclude(file_system__in=["CDFS", "UDF"])
             .select_related("device"))
    rows = []
    for disk in disks:
        pct = disk.free_bytes * 100 / disk.size_bytes
        if pct >= FREE_LIST:
            continue
        state = "bad" if pct < FREE_BAD else "warn" if pct < FREE_WARN else "ok"
        d = disk.device
        rows.append({
            "state": state, "hostname": d.hostname, "drive": disk.name, "label": disk.volume_name,
            "size": disk.size_bytes, "free": disk.free_bytes, "pct": round(pct, 1), "user": d.current_user,
            "seen": timezone.localdate(d.last_seen_at) if d.last_seen_at else None,
            "row_state": state, "row_url": device_url(d),
        })
    return sorted(rows, key=lambda r: r["pct"])


@report(
    slug="drive-health", scoped=True, title="Drive health", group="Inventory",
    description=f"Physical drives as reported by the helpdesk agent: SSD wear (warn {WEAR_WARN}%, bad {WEAR_BAD}%), "
                "SMART / NVMe warnings, bad sectors, temperature.",
    flagged_label="need attention",
    note="Only computers running the helpdesk agent report drive health.",
    columns=[
        Column("state", "Status", "state", 12), Column("hostname", "Computer", width=20), Column("model", "Drive", width=28),
        Column("kind", "Type", width=12), Column("size", "Size", "bytes", 11), Column("wear", "Wear %", "pct", 9),
        Column("hours", "Powered on", width=20), Column("written", "Written", "bytes", 12),
        Column("problems", "Problems", "long", 36),
    ],
)
def drive_health(params):
    rows = []
    for d in computers(params).exclude(facts={}):
        for drive in drive_rows(d):
            rows.append({
                "state": drive["state"], "hostname": d.hostname, "model": drive["model"], "kind": drive["kind"],
                "size": drive["size"], "wear": drive["wear"], "hours": drive["hours"], "written": drive["written"],
                "problems": ", ".join(drive["problems"]), "row_state": drive["state"], "row_url": device_url(d),
            })
    order = {"bad": 0, "warn": 1, "unknown": 2, "ok": 3}
    return sorted(rows, key=lambda r: (order.get(r["state"], 2), -(r["wear"] or 0)))


SECURITY_COLUMNS = ("TPM", "Secure Boot", "Secure Boot certs", "Disk encryption", "Antivirus", "Last patch", "Reboot",
                    "Battery")
# The device page names the check for the OS (BitLocker C: / Disk encryption /); the report has one column.
SECURITY_SAME = {"BitLocker C:": "Disk encryption", "Disk encryption /": "Disk encryption"}


@report(
    slug="security", scoped=True, title="Security posture", group="Inventory",
    description="TPM, Secure Boot (and its 2023 certificates), disk encryption (BitLocker or LUKS), antivirus, patch age and pending reboots per computer.",
    flagged_label="with a problem",
    note="Only computers running the helpdesk agent report these.",
    columns=[Column("state", "Status", "state", 12), Column("hostname", "Computer", width=20)]
    + [Column(label, label, width=16) for label in SECURITY_COLUMNS]
    + [Column("problems", "Problems", "long", 36)],
)
def security(params):
    rows = []
    for d in computers(params).exclude(facts={}).prefetch_related("disks"):
        checks = security_checks(d)
        row = {"hostname": d.hostname, "row_url": device_url(d)}
        for c in checks:
            row[SECURITY_SAME.get(c["label"], c["label"])] = c["value"]
        row["problems"] = ", ".join(
            f"{c['label']}: {c['value']}" + (f" ({c['detail']})" if c["detail"] else "")
            for c in checks if c["state"] in ("warn", "bad")
        )
        row["state"] = row["row_state"] = worst([c["state"] for c in checks])
        rows.append(row)
    order = {"bad": 0, "warn": 1, "unknown": 2, "ok": 3}
    return sorted(rows, key=lambda r: (order[r["state"]], r["hostname"].lower()))


def warranty_text(ends, today):
    if ends is None:
        return ""
    if ends < today:
        return "Expired"
    days = (ends - today).days
    return f"Ends in {days} day{'s' if days != 1 else ''}" if days <= 90 else "In warranty"


@report(
    slug="lifecycle", title="Lifecycle", group="Inventory", type_filter=True,
    description="Hardware by age against its type's typical life: what's due for replacement, "
                "what's still under warranty, and what it will cost.",
    flagged_label="due within a year or overdue",
    note="Typical life per type is set under Admin > Asset types. Virtual machines are left out. "
         "Cost estimates use the purchase price, or the type's average when it's missing.",
    columns=[
        Column("state", "Status", "state", 12), Column("hostname", "Asset", width=22), Column("type", "Type", width=12),
        Column("model", "Model", width=28), Column("purchased", "Purchased", "date", 13),
        Column("age", "Age (years)", "num", 11), Column("replace_by", "Replace by", "date", 13),
        Column("warranty_ends", "Warranty ends", "date", 13), Column("warranty", "Warranty", width=14),
        Column("price", "Price", "money", 11), Column("user", "Assigned to", width=22),
        Column("site", "Location", width=16),
    ],
)
def lifecycle_report(params):
    today = timezone.localdate()
    devices = Device.objects.filter(retired=False, is_virtual=False, asset_type__replace_years__gt=0) \
        .select_related("asset_type", "site", "primary_user")
    if params.get("type"):
        devices = devices.filter(asset_type=params["type"])
    rows = []
    for d in devices:
        years = d.asset_type.replace_years
        age = replace_by = None
        if d.purchase_date:
            age = round((today - d.purchase_date).days / 365.25, 1)
            replace_by = add_years(d.purchase_date, years)
        state = ("unknown" if replace_by is None else "bad" if replace_by <= today
                 else "warn" if replace_by <= add_years(today, 1) else "ok")
        rows.append({
            "state": state, "hostname": d.hostname, "type": d.asset_type.name,
            "type_id": d.asset_type_id, "life": years,
            "model": " ".join(x for x in (d.manufacturer, d.model) if x), "purchased": d.purchase_date,
            "age": age, "replace_by": replace_by, "warranty_ends": d.warranty_expires,
            "warranty": warranty_text(d.warranty_expires, today), "price": d.purchase_price,
            "user": str(d.primary_user) if d.primary_user else d.current_user,
            "site": str(d.site or ""), "row_state": state, "row_url": device_url(d),
        })
    order = {"bad": 0, "warn": 1, "unknown": 2, "ok": 3}
    return sorted(rows, key=lambda r: (order[r["state"]], r["replace_by"] or date.max, r["hostname"].lower()))


def add_years(d, years):
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # Feb 29
        return d.replace(year=d.year + years, day=28)


def replacement_plan(rows, years_ahead=3):
    """Overdue, then each calendar year ahead: how many of each type, and roughly what
    replacing them costs (purchase price, else the type's average). Rows with no purchase
    date are counted apart, since we can't place them."""
    today = timezone.localdate()
    prices = {}
    for r in rows:
        if r["price"] is not None:
            prices.setdefault(r["type"], []).append(r["price"])
    average = {t: sum(p) / len(p) for t, p in prices.items()}
    buckets = [{"label": "Overdue", "key": "overdue"}] + [
        {"label": str(y) if y != today.year else f"Rest of {y}", "key": y}
        for y in range(today.year, today.year + years_ahead)]
    for b in buckets:
        b.update(count=0, cost=Decimal(0), guessed=False, unpriced=0, types={})
    index = {b["key"]: b for b in buckets}
    unknown = 0
    for r in rows:
        if r["replace_by"] is None:
            unknown += 1
            continue
        b = index.get("overdue" if r["replace_by"] <= today else r["replace_by"].year)
        if b is None:
            continue
        price = r["price"] if r["price"] is not None else average.get(r["type"])
        b["count"] += 1
        b["types"][r["type"]] = b["types"].get(r["type"], 0) + 1
        if price is None:
            b["unpriced"] += 1  # no price for it or anything of its type
        else:
            b["cost"] += price
            b["guessed"] |= r["price"] is None
    for b in buckets:
        b["priced"] = b["count"] - b["unpriced"]
        b["types"] = sorted(b["types"].items(), key=lambda kv: (-kv[1], kv[0]))
        b["cost"] = round(b["cost"])
    return {"buckets": buckets, "unknown": unknown}


REPORTS["lifecycle"].summary = replacement_plan


@report(
    slug="stale-devices", title="Not checking in", group="Inventory",
    description=f"Active computers no agent has heard from in {STALE_DAYS}+ days. Retire them or fix the agent.",
    flagged_label="silent",
    columns=[
        Column("hostname", "Computer", width=22), Column("type", "Type", width=12), Column("model", "Model", width=26),
        Column("user", "Last user", width=22), Column("location", "Location", width=18),
        Column("seen", "Last seen", "date", 13), Column("days", "Days silent", "int", 11),
    ],
)
def stale_devices(params):
    cutoff = timezone.now() - timedelta(days=STALE_DAYS)
    rows = []
    for d in computers().filter(Q(last_seen_at__lt=cutoff) | Q(last_seen_at=None)):
        rows.append({
            "hostname": d.hostname, "type": str(d.asset_type or ""), "model": " ".join(x for x in (d.manufacturer, d.model) if x),
            "user": d.current_user, "location": " · ".join(x for x in (str(d.site or ""), d.location) if x),
            "seen": timezone.localdate(d.last_seen_at) if d.last_seen_at else None,
            "days": (timezone.now() - d.last_seen_at).days if d.last_seen_at else None,
            "row_state": "warn", "row_url": device_url(d),
        })
    return sorted(rows, key=lambda r: (r["seen"] is None, r["seen"] or date.min), reverse=False)


@report(
    slug="agent-rollout", title="Agent rollout", group="Inventory",
    description=f"Computers seen in the last {STALE_DAYS} days and which agent they run. "
                "Coming from Spiceworks? Everything should be on the helpdesk agent before you shut it off.",
    flagged_label="still Spiceworks-only",
    columns=[
        Column("state", "Status", "state", 12), Column("hostname", "Computer", width=22), Column("type", "Type", width=12),
        Column("agent", "Helpdesk agent", width=16), Column("agent_seen", "Agent last contact", "date", 14),
        Column("sw", "Spiceworks agent", width=16), Column("sw_seen", "Spiceworks last contact", "date", 14),
        Column("sw_installed", "Spiceworks in Programs", width=14),
    ],
)
def agent_rollout(params):
    cutoff = timezone.now() - timedelta(days=STALE_DAYS)
    devices = computers().filter(last_seen_at__gte=cutoff).prefetch_related(
        Prefetch("agents", queryset=Agent.objects.exclude(status__in=[Agent.Status.REJECTED, Agent.Status.RETIRED])
                 .order_by("-last_contact_at"))
    )
    # Only the helpdesk agent's software list is current, so only ask it.
    sw_installed = set(SoftwareInstall.objects.filter(
        device__in=devices, software__name__istartswith="Spiceworks Agent").values_list("device_id", flat=True))
    rows = []
    for d in devices:
        natives = [a for a in d.agents.all() if a.kind == Agent.Kind.NATIVE]
        native = next((a for a in natives if a.status == Agent.Status.APPROVED), natives[0] if natives else None)
        legacy = next((a for a in d.agents.all() if a.kind == Agent.Kind.SPICEWORKS), None)
        state = "ok" if native and native.status == Agent.Status.APPROVED else "warn"
        rows.append({
            "state": state, "hostname": d.hostname, "type": str(d.asset_type or ""),
            "agent": native.get_status_display() if native else "—",
            "agent_seen": timezone.localdate(native.last_contact_at) if native and native.last_contact_at else None,
            "sw": legacy.get_status_display() if legacy else "—",
            "sw_seen": timezone.localdate(legacy.last_contact_at) if legacy and legacy.last_contact_at else None,
            "sw_installed": ("Yes" if d.pk in sw_installed else "No")
                            if native and native.status == Agent.Status.APPROVED and native.last_report_at else "—",
            "row_state": state, "row_url": device_url(d),
        })
    return sorted(rows, key=lambda r: (r["state"] == "ok", r["hostname"].lower()))


def search_words(q):
    return [w for w in (q or "").split() if w][:10]


@report(
    slug="asset-notes", title="Asset notes", group="Inventory", search=True,
    description="Every dated note on an asset (including the logs brought over from Spiceworks) and each "
                "asset's “About this asset” description. Search for a part number, a vendor, a person, "
                "anything: every word has to appear.",
    flagged_label="",
    columns=[
        Column("hostname", "Asset", width=22), Column("type", "Type", width=14), Column("what", "Kind", width=12),
        Column("at", "Date", "date", 13), Column("by", "By", width=18), Column("text", "Note", "long", 80),
    ],
)
def asset_notes(params):
    words = search_words(params.get("q"))
    notes = DeviceNote.objects.select_related("device__asset_type", "by")
    devices = Device.objects.exclude(notes="").select_related("asset_type")
    for w in words:
        notes = notes.filter(text__icontains=w)
        devices = devices.filter(notes__icontains=w)

    def kind(d):
        return f"{d.asset_type or 'Unclassified'}{' · retired' if d.retired else ''}"

    rows = [{
        "hostname": n.device.hostname, "type": kind(n.device),
        "what": "From Spiceworks" if n.spiceworks_id else "Note", "at": timezone.localdate(n.at),
        "by": str(n.by or ""), "text": n.text, "row_url": f"{device_url(n.device)}#notes", "highlight": words,
    } for n in notes]
    rows += [{
        "hostname": d.hostname, "type": kind(d), "what": "About this asset", "at": None, "by": "",
        "text": d.notes, "row_url": f"{device_url(d)}#notes", "highlight": words,
    } for d in devices.order_by("hostname")]
    return rows
