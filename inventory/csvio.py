"""Assets in and out of spreadsheets.

Export writes the columns import reads, so export -> edit in Excel -> import is a round trip.
Import is two steps: plan() reads the file and says, row by row, what would happen (nothing is
saved); apply() does it. A row finds its asset by ID (from an export), else serial number, else
name; with none it's a new asset. A blank cell leaves the asset's value alone. A row with a
problem is skipped, the others go in. Every change goes through inventory.assets, so it lands
in the asset's history like an edit made by hand."""

import copy
import csv
import io
import ipaddress
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from accounts.models import User

from . import assets
from .models import AssetType, CustomField, Device, DeviceEvent, DeviceStatus, Site
from .types import LEGACY, type_named

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 5000
MAX_COLUMNS = 200
MAX_SHEET_ROWS = 50_000  # rows read from a sheet, blank ones too, before giving up
MAX_SHEET_CELLS = 2_000_000  # cells read, blank ones too
MAX_UNZIPPED = 50 * 1024 * 1024  # an .xlsx is a zip: its files unpacked, all together


@dataclass(frozen=True)
class Column:
    key: str
    header: str
    aliases: tuple = ()
    imports: bool = True  # False: export only (the agent or the app owns it)


COLUMNS = [
    Column("id", "ID", ("asset id", "omnarius id")),
    Column("hostname", "Name", ("hostname", "asset", "asset name", "computer name", "device name", "device")),
    Column("asset_type", "Type", ("asset type", "device type", "category")),
    Column("status", "Status", ("asset status", "lifecycle")),
    Column("manufacturer", "Manufacturer", ("make", "vendor", "brand", "mfr")),
    Column("model", "Model", ("model number", "model name")),
    Column("serial_number", "Serial number", ("serial", "serial #", "serial no", "serial no.", "s/n", "sn", "service tag")),
    Column("asset_tag", "Asset tag", ("tag", "asset #", "asset number", "asset no", "inventory number")),
    Column("person", "Assigned to", ("user", "owner", "primary user", "person", "employee", "assigned user")),
    Column("site", "Location", ("site", "office")),
    Column("location", "Where exactly", ("room", "physical location", "where in the building", "where", "area")),
    Column("ip_address", "IP address", ("ip", "ip addr")),
    Column("mac_address", "MAC address", ("mac", "mac addr")),
    Column("purchase_date", "Purchase date", ("purchased", "date purchased", "bought")),
    Column("purchase_price", "Purchase price", ("price", "cost")),
    Column("purchase_order", "Purchase order", ("po", "po #", "po number", "purchase reference", "invoice", "order number")),
    Column("warranty_expires", "Warranty expires", ("warranty", "warranty expiration", "warranty end", "warranty expiry",
                                                    "warranty date")),
    Column("notes", "Notes", ("description", "comments", "comment")),
    Column("retired", "Retired", ("archived", "is retired")),
    Column("retired_at", "Retired on", ("retired date", "date retired")),
    Column("retired_notes", "Retired notes", ("retirement notes", "disposal")),
    Column("attached_to", "Attached to", imports=False),
    Column("os_name", "OS", ("operating system",), imports=False),
    Column("last_seen_at", "Last seen", imports=False),
]
BY_KEY = {c.key: c for c in COLUMNS}
DATE_KEYS = {"purchase_date", "warranty_expires", "retired_at"}
TEXT_KEYS = {"hostname": 255, "manufacturer": 255, "model": 255, "serial_number": 255, "asset_tag": 255,
             "location": 255, "mac_address": 64, "purchase_order": 255, "notes": 100_000, "retired_notes": 255}


def norm(text):
    return re.sub(r"[\s_]+", " ", (text or "").strip().strip(":").lower())


def custom_fields():
    return list(CustomField.objects.prefetch_related("types"))


def fields_for_mapping(cfs=None):
    """(value, label) for the column dropdowns: our importable columns, then custom fields."""
    cfs = custom_fields() if cfs is None else cfs
    return ([(c.key, c.header) for c in COLUMNS if c.imports]
            + [(cf.key, f"{cf.name} (custom)") for cf in cfs])


def guess_mapping(headers, cfs):
    """Header -> our field key ('' = ignore). Each field is taken by its first column only."""
    names = {}
    for c in COLUMNS:
        for name in (c.header, c.key, *c.aliases):
            names.setdefault(norm(name), c.key)
    for cf in cfs:
        names.setdefault(norm(cf.name), cf.key)
    taken, mapping = set(), []
    for h in headers:
        key = names.get(norm(h), "")
        if key and (key in taken or (key in BY_KEY and not BY_KEY[key].imports)):
            key = ""
        taken.add(key)
        mapping.append(key)
    return mapping


# ---------- reading the file ----------

class FileError(ValueError):
    pass


def read_upload(upload):
    """An uploaded .csv or .xlsx as CSV text (that's what the preview carries to the import step)."""
    if upload.size > MAX_BYTES:
        raise FileError("That file is over 2 MB. Split it up.")
    raw = upload.read()
    if upload.name.lower().endswith((".xlsx", ".xlsm")):
        text = xlsx_to_csv(raw).replace("\x00", "")
        if len(text.encode()) > MAX_BYTES:
            raise FileError("That sheet is over 2 MB as CSV. Split it up.")
        return text
    # Excel's "Unicode Text" is UTF-16, with a byte-order mark.
    encodings = ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252")
    for encoding in encodings:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" in text:
            break  # not text (or UTF-16 without its mark): PostgreSQL can't store it anyway
        return text
    raise FileError("Couldn't read that file as text. Save it as CSV (UTF-8) and try again.")


def xlsx_to_csv(raw):
    """The first sheet as CSV text. A small .xlsx can unpack to a huge sheet, so the limits
    are checked while it's read, not after."""
    import zipfile
    from openpyxl import load_workbook
    try:
        # Some parts (shared strings) are read in full when the workbook opens, before any
        # row is: so the unpacked size is checked first, by unpacking it (what the entries
        # declare is only what the file says).
        too_big = FileError("That spreadsheet is too big once unpacked. Copy just the assets into a new file.")
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            entries = z.infolist()
            if len(entries) > 1000 or sum(i.file_size for i in entries) > MAX_UNZIPPED:
                raise too_big
            unpacked = 0
            for entry in entries:
                with z.open(entry) as member:
                    while chunk := member.read(1024 * 1024):
                        unpacked += len(chunk)
                        if unpacked > MAX_UNZIPPED:
                            raise too_big
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except FileError:
        raise
    except Exception:
        raise FileError("Couldn't open that spreadsheet.")
    try:
        sheet = book.worksheets[0]
        # Rows as long as their own last cell, not padded out to the size the file claims.
        sheet.reset_dimensions()
        out = io.StringIO()
        writer = csv.writer(out)
        rows = cells = 0
        for n, row in enumerate(sheet.iter_rows(values_only=True)):
            cells += len(row)
            if n >= MAX_SHEET_ROWS or cells > MAX_SHEET_CELLS:
                raise FileError(f"That sheet goes on past {MAX_SHEET_ROWS} rows. Copy just the assets into a new sheet.")
            if len(row) > MAX_COLUMNS and any(v is not None for v in row[MAX_COLUMNS:]):
                raise FileError(f"That sheet has more than {MAX_COLUMNS} columns.")
            row = list(row[:MAX_COLUMNS])
            while row and row[-1] is None:
                row.pop()
            if not any(v is not None and str(v).strip() for v in row):
                continue
            rows += 1
            if rows - 1 > MAX_ROWS:
                raise FileError(f"That sheet has more than {MAX_ROWS} rows; the most at once is {MAX_ROWS}.")
            writer.writerow(["" if v is None else v.date().isoformat() if isinstance(v, datetime) and not v.time()
                             else v.isoformat() if isinstance(v, (date, datetime)) else v for v in row])
            if out.tell() > MAX_BYTES:
                raise FileError("That sheet is over 2 MB as CSV. Split it up.")
        return out.getvalue()
    except FileError:
        raise
    except Exception:
        raise FileError("Couldn't read that spreadsheet.")
    finally:
        book.close()


def rows_of(text):
    """(headers, rows) from CSV text: comma, semicolon or tab separated; blank rows dropped."""
    # Only the separator is guessed, from the header line; quoting is always Excel's. (The
    # sniffer's quoting guess goes wrong on inch marks: 19" LCD.)
    header = text.lstrip("\ufeff").split("\n", 1)[0]
    delimiter = max(",;\t", key=header.count) if any(header.count(d) for d in ",;\t") else ","
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in r)]
    if not rows:
        raise FileError("That file is empty.")
    if len(rows) - 1 > MAX_ROWS:
        raise FileError(f"That file has {len(rows) - 1} rows; the most at once is {MAX_ROWS}.")
    if max(len(r) for r in rows) > MAX_COLUMNS:
        raise FileError(f"That file has more than {MAX_COLUMNS} columns.")
    headers = [h.strip() for h in rows[0]]
    width = len(headers)
    return headers, [(r + [""] * width)[:width] for r in rows[1:]]


# ---------- reading values ----------

class Bad(ValueError):
    pass


DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d", "%m-%d-%Y", "%d-%b-%Y", "%d-%b-%y", "%b %d %Y",
                "%B %d %Y", "%d %b %Y", "%d %B %Y")


def parse_date(text):
    text = text.strip().replace(",", " ")
    text = " ".join(text.split())
    text = re.sub(r"[T ]\d{1,2}:\d{2}(:\d{2})?(\.\d+)?( ?[AP]M)?( ?(UTC|Z|[+-]\d{2}:?\d{2}))?$", "", text, flags=re.I)
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise Bad(f"“{text}” isn't a date (use 2026-12-31 or 12/31/2026)")


def parse_money(text):
    try:
        value = Decimal(text.replace("$", "").replace(",", "").strip())
    except InvalidOperation:
        value = None
    if value is None or not value.is_finite():  # "NaN" and "Infinity" parse
        raise Bad(f"“{text}” isn't an amount")
    if value < 0 or value >= Decimal("100000000"):
        raise Bad(f"“{text}” is out of range")
    return value.quantize(Decimal("0.01"))


YES = {"yes", "y", "true", "1", "x", "retired"}
NO = {"no", "n", "false", "0", "active"}


def parse_yes_no(text):
    t = text.strip().lower()
    if t in YES:
        return True
    if t in NO:
        return False
    raise Bad(f"“{text}” isn't yes or no")


def find_person(text):
    from tickets.views import find_user  # tickets imports inventory; keep this lazy
    return (find_user(text) or User.objects.filter(username__iexact=text.strip()).first()
            or User.objects.filter(display_name__iexact=text.strip()).first())


def type_for(raw):
    """(existing type or None, name of a type the import would add or '')."""
    raw = " ".join(raw.split())[:64]
    if not raw or raw.lower() == "unknown":
        return None, ""
    name = LEGACY.get(raw.lower(), raw)
    found = AssetType.objects.filter(name__iexact=name).first()
    return (found, "") if found else (None, name)


def custom_value(cf, text):
    """A cell as stored in Device.custom (see forms.to_json)."""
    if cf.kind == CustomField.Kind.NUMBER:
        try:
            value = Decimal(text.replace(",", "").strip())
        except InvalidOperation:
            value = None
        if value is None or not value.is_finite():  # "NaN" and "Infinity" parse
            raise Bad(f"{cf.name}: “{text}” isn't a number")
        return int(value) if value == value.to_integral_value() else float(value)
    if cf.kind == CustomField.Kind.DATE:
        try:
            return parse_date(text).isoformat()
        except Bad as e:
            raise Bad(f"{cf.name}: {e}")
    if cf.kind == CustomField.Kind.YESNO:
        try:
            return parse_yes_no(text)
        except Bad as e:
            raise Bad(f"{cf.name}: {e}")
    if cf.kind == CustomField.Kind.CHOICE:
        for option in cf.options:
            if option.lower() == text.strip().lower():
                return option
        raise Bad(f"{cf.name}: “{text}” isn't one of {', '.join(cf.options)}")
    return text.strip()[:500]


# ---------- the plan ----------

@dataclass
class Row:
    line: int  # spreadsheet row number (the header is row 1)
    name: str = ""
    action: str = ""  # new | update | same | skip
    device: Device = None
    values: dict = field(default_factory=dict)  # our key -> parsed value (only non-blank cells)
    changes: list = field(default_factory=list)  # (label, before, after) for the preview
    problems: list = field(default_factory=list)
    notes: list = field(default_factory=list)  # fine, but worth a look: a new type or location


def show(value):
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def plan(text, mapping=None):
    """What importing this CSV text would do. Returns (headers, mapping, rows, summary)."""
    cfs = custom_fields()
    cf_by_key = {cf.key: cf for cf in cfs}
    headers, raw_rows = rows_of(text)
    allowed = {k for k, _ in fields_for_mapping(cfs)}
    if mapping is None:
        mapping = guess_mapping(headers, cfs)
    mapping = [(m if m in allowed else "") for m in (list(mapping) + [""] * len(headers))[:len(headers)]]
    statuses = {s.name.lower(): s for s in DeviceStatus.objects.all()}
    sites = {s.name.lower(): s for s in Site.objects.all()}
    seen_devices, seen_serials = {}, {}
    rows = []
    for n, raw in enumerate(raw_rows, start=2):
        row = Row(line=n)
        cells = {}
        for key, cell in zip(mapping, raw):
            cell = cell.strip()
            if cell[:1] == "'" and guarded(cell[1:]):
                cell = cell[1:]  # our export's guard against Excel formulas
            if key and cell and key not in cells:
                cells[key] = cell
        if not cells:
            continue
        row.name = cells.get("hostname") or cells.get("serial_number") or ""
        # Which asset is it?
        device = None
        if cells.get("id"):
            device = Device.objects.filter(pk=cells["id"]).first() if cells["id"].isdigit() and len(cells["id"]) < 16 else None
            if device is None:
                row.problems.append(f"No asset with ID {cells['id']}")
        elif cells.get("serial_number"):
            device = Device.objects.filter(serial_number__iexact=cells["serial_number"]).order_by("retired", "pk").first()
        elif cells.get("hostname"):
            named = list(Device.objects.filter(hostname__iexact=cells["hostname"])[:2])
            if len(named) == 2:
                row.problems.append(f"Several assets are called {cells['hostname']}; add a serial number or ID column")
            elif named:
                device = named[0]
        row.device = device
        if device and device.pk in seen_devices:
            row.problems.append(f"Same asset as row {seen_devices[device.pk]}")
        if device:
            seen_devices.setdefault(device.pk, n)
            row.name = row.name or device.hostname
        serial = cells.get("serial_number", "").lower()
        if serial:
            if serial in seen_serials and not (device and seen_devices[device.pk] != n):  # else said above
                row.problems.append(f"Same serial number as row {seen_serials[serial]}")
            seen_serials.setdefault(serial, n)
            twin = Device.objects.filter(serial_number__iexact=serial).exclude(pk=device.pk if device else None).first()
            if twin and device:
                row.problems.append(f"{twin.hostname} already has serial number {cells['serial_number']}")
        if not device and not row.name:
            row.problems.append("A new asset needs a name or serial number")

        # Each value, parsed and compared with what the asset has.
        values = {}
        for key, text in cells.items():
            try:
                if key == "id":
                    continue
                if key in TEXT_KEYS:
                    values[key] = text[:TEXT_KEYS[key]]
                elif key in DATE_KEYS:
                    values[key] = parse_date(text)
                elif key == "purchase_price":
                    values[key] = parse_money(text)
                elif key == "retired":
                    values[key] = parse_yes_no(text)
                elif key == "ip_address":
                    try:
                        values[key] = str(ipaddress.ip_address(text))
                    except ValueError:
                        raise Bad(f"“{text}” isn't an IP address")
                elif key == "asset_type":
                    kind, new = type_for(text)
                    if new:
                        row.notes.append(f"New type {new}")
                    values[key] = kind or new
                elif key == "status":
                    status = statuses.get(text.lower())
                    if status is None:
                        raise Bad(f"No status called {text} (have: {', '.join(s.name for s in statuses.values())})")
                    values[key] = status
                elif key == "site":
                    site = sites.get(text.lower())
                    if site is None:
                        row.notes.append(f"New location {text[:64]}")
                    values[key] = site or text[:64]
                elif key == "person":
                    person = find_person(text)
                    if person is None:
                        raise Bad(f"No one called {text}")
                    values[key] = person
                elif key in cf_by_key:
                    values[key] = custom_value(cf_by_key[key], text)
            except Bad as e:
                row.problems.append(str(e))
        if not device and not values.get("hostname") and values.get("serial_number"):
            values["hostname"] = values["serial_number"]
        row.values = values

        # Custom fields only count for the types they're for.
        kind = values.get("asset_type") if "asset_type" in values else (device.asset_type if device else None)
        for key in [k for k in values if k in cf_by_key]:
            cf = cf_by_key[key]
            type_ids = {t.pk for t in cf.types.all()}
            if type_ids and not (isinstance(kind, AssetType) and kind.pk in type_ids):
                row.notes.append(f"{cf.name} skipped: not used for {kind or 'unclassified'} assets")
                del values[key]

        for key, value in values.items():
            label = BY_KEY[key].header if key in BY_KEY else cf_by_key[key].name
            before = current(device, key, cf_by_key) if device else None
            if device is None or not same(before, value):
                row.changes.append((label, show(before) if device else "", show(value)))
        if row.problems:
            row.action = "skip"
        elif device is None:
            row.action = "new"
        else:
            row.action = "update" if row.changes else "same"
        rows.append(row)
    summary = {a: sum(1 for r in rows if r.action == a) for a in ("new", "update", "same", "skip")}
    return headers, mapping, rows, summary


def current(device, key, cf_by_key):
    if key == "person":
        return device.primary_user
    if key in ("asset_type", "status", "site"):
        return getattr(device, key)
    if key in cf_by_key:
        return device.custom.get(key)
    return getattr(device, key)


def same(before, after):
    if isinstance(after, str) and not isinstance(before, (str, type(None))):
        return False  # a new type or location (by name) is never the same as what's there
    if isinstance(before, str) and isinstance(after, str):
        return before.strip() == after.strip()
    return before == after


# ---------- doing it ----------

@transaction.atomic
def apply(text, mapping, by):
    """Import for real. Re-plans from the same text (the database may have moved on since the
    preview) and returns the summary of what was done."""
    headers, mapping, rows, summary = plan(text, mapping)
    cf_keys = {cf.key for cf in custom_fields()}
    # Computers before what's attached to them: giving a laptop to someone takes its dock
    # along, so the dock's own row then finds nothing to change (instead of being given
    # away first, which would detach it from the laptop).
    rows = sorted(rows, key=lambda r: not (r.device and r.device.is_computer))
    for row in rows:
        if row.action not in ("new", "update"):
            continue
        values = dict(row.values)
        if isinstance(values.get("asset_type"), str):
            values["asset_type"] = type_named(values["asset_type"])
        if isinstance(values.get("site"), str):
            values["site"], _ = Site.objects.get_or_create(name=values["site"], defaults={"order": 900})
        person = values.pop("person", None)
        custom = {k: values.pop(k) for k in list(values) if k in cf_keys}
        if values.get("retired") and not values.get("retired_at"):
            values["retired_at"] = (row.device.retired_at if row.device and row.device.retired else None) or date.today()
        if row.device is None:
            device = Device.objects.create(custom=custom, **values)
            assets.log(device, DeviceEvent.Kind.ADDED, by, detail="from a spreadsheet")
            if person:
                assets.assign(device, person, by)
            continue
        device = Device.objects.get(pk=row.device.pk)  # earlier rows may have changed it
        before = copy.copy(device)
        for key, value in values.items():
            setattr(device, key, value)
        if custom:
            device.custom = {**device.custom, **custom}
        if person:
            device.primary_user = person
        device.updated_at = timezone.now()
        device.save()
        assets.record_edit(device, before, by)
    return summary


# ---------- export ----------

def guarded(text):
    """Would Excel (or another spreadsheet) take this cell as a formula? = + - @ first, also
    after spaces, or a tab / line break first."""
    return text[:1] in ("\t", "\r", "\n") or text.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@")


def safe(value):
    """A cell Excel won't run: a ' in front of anything it would take as a formula."""
    text = show(value) if not isinstance(value, str) else value
    if text == "—":
        text = ""
    return "'" + text if guarded(text) else text


def export(devices):
    """CSV text of these assets, with the headers import reads back."""
    cfs = custom_fields()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([c.header for c in COLUMNS] + [safe(cf.name) for cf in cfs])
    devices = devices.select_related("asset_type", "status", "site", "primary_user", "attached_to").order_by("hostname", "pk")
    for d in devices.iterator(chunk_size=500):
        row = []
        for c in COLUMNS:
            if c.key == "id":
                value = str(d.pk)
            elif c.key == "person":
                p = d.primary_user
                value = f"{p} <{p.email}>" if p and p.email else (str(p) if p else "")
            elif c.key == "attached_to":
                value = d.attached_to.hostname if d.attached_to else ""
            elif c.key == "last_seen_at":
                value = timezone.localtime(d.last_seen_at).strftime("%Y-%m-%d %H:%M") if d.last_seen_at else ""
            elif c.key == "retired":
                value = "Yes" if d.retired else ""
            else:
                value = getattr(d, c.key)
            row.append(safe(value if value is not None else ""))
        for cf in cfs:
            v = d.custom.get(cf.key)
            row.append(safe("" if v is None else ("Yes" if v is True else "No" if v is False else str(v))))
        writer.writerow(row)
    return out.getvalue()


def template():
    """Headers only, for starting a spreadsheet from scratch."""
    return ",".join(c.header for c in COLUMNS if c.imports and c.key != "id") + "\r\n"
