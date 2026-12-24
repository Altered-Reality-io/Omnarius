"""
Import users, inventory and helpdesk history from a Spiceworks 7.5
spiceworks_prod.db (SQLite).

Safe to re-run: every row is matched on its Spiceworks id, so a second run
updates in place instead of duplicating. --dry-run does everything inside a
transaction and rolls it back.

Spiceworks (Rails 2.3, no config.time_zone) stores naive *server-local*
timestamps, so --source-tz must be the timezone the old server ran in.
"""

import ipaddress
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.files import File
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.utils import timezone

from accounts.models import SpiceworksAlias, User
from agents.models import Agent
from inventory.models import (
    CustomField, Device, DeviceFile, DeviceNote, DeviceStatus, Disk, NetworkAdapter, Site, Software, SoftwareInstall, SoftwareLicense,
)
from inventory import places
from inventory.types import type_named
from tickets.models import Attachment, Category, Comment, Ticket, TimeEntry
from tickets.services import safe_filename


def display_name(name):
    """The name shown for an imported file: no path, no control characters, fits the field."""
    name = str(name or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:255] or "attachment"


ROLE_MAP = {
    "developer": User.Role.ADMIN,
    "admin": User.Role.ADMIN,
    "helpdesk_admin": User.Role.TECH,
    "helpdesk_tech": User.Role.TECH,
    "reporting": User.Role.TECH,
    "end_user": User.Role.END_USER,
}

def looks_like_date(text):
    try:
        datetime.fromisoformat(text.strip().removesuffix(" UTC"))
        return True
    except ValueError:
        return False


# Spiceworks custom attributes (c_* columns) that have a column of their own here; any other
# c_* column becomes a custom field.
SPICEWORKS_COLUMNS_WE_USE = {"c_purchase_date", "c_purchase_price", "c_warranty_expires", "c_purchase_order",
                             "c_deployed_location", "c_is_retired", "c_retired", "c_retired_notes"}
SPICEWORKS_CUSTOM_NAMES = {"c_office_connection_type": "Connects to office via",
                           "c_win_eleven_capable": "Windows 11 capable", "c_last_maintenance_date": "Last maintenance"}

# Spiceworks wrote its own automation as ordinary "response" comments; about
# 9k of 15k replies are these. They become event lines so the conversation
# reads like a conversation. "Ticket closed: <resolution>" keeps its text.
SYSTEM_LINE = re.compile(
    r"^(?:Assigned to .{1,80}|Unassigned\.?|Ticket closed\b.*|Ticket re-?opened\b.*|Creator changed to .{1,80}"
    r"|(?:Priority|Category|Due date|Status|Summary) changed\b.*)$",
    re.DOTALL,
)

COMMENT_KINDS = {
    "response": Comment.Kind.COMMENT,
    "note": Comment.Kind.NOTE,
    # purchase/labor/subticket rows are app-written history lines.
}


class Command(BaseCommand):
    help = "Import a Spiceworks 7.5 spiceworks_prod.db"

    def add_arguments(self, parser):
        parser.add_argument("db", help="Path to spiceworks_prod.db")
        parser.add_argument(
            "--uploads",
            help="Spiceworks data/uploads directory (holds Ticket/<id>/ and Device/<id>/ files)",
        )
        parser.add_argument("--source-tz", default=settings.TIME_ZONE,
                            help="Timezone the Spiceworks server ran in (default: %(default)s)")
        parser.add_argument("--dry-run", action="store_true", help="Roll everything back at the end")
        parser.add_argument("--notes-only", action="store_true",
                            help="Only bring over device notes (the Notes tab), matching users and devices "
                                 "already imported. Leaves everything else as it is in Omnarius.")
        parser.add_argument("--license-pcs-only", action="store_true",
                            help="Only link license keys to the PCs Spiceworks recorded them on, matching "
                                 "licenses and devices already imported. Adds links, changes nothing else.")

    def handle(self, *args, **opts):
        path = Path(opts["db"])
        if not path.is_file():
            raise CommandError(f"{path} not found")
        with path.open("rb") as f:
            header = f.read(20)
        if len(header) == 20 and header[18] == 2:
            # The live Spiceworks database runs in WAL mode. Reading one needs write access to its
            # folder (which a read-only mount doesn't give), and recent changes may still sit in
            # the -wal file beside it.
            raise CommandError(
                f"{path} is in WAL mode. Convert the copy first, with its -wal file (if any) next to it:\n"
                f'  sqlite3 {path} "PRAGMA journal_mode=DELETE;"'
            )
        # Read-only: never risk writing to the only copy of the old data.
        self.src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.src.row_factory = sqlite3.Row
        self.tz = ZoneInfo(opts["source_tz"])
        self.uploads = Path(opts["uploads"]) if opts["uploads"] else None
        self.stats = Counter()
        self.comment_types = Counter()
        # Files saved to storage. The database rollback can't undo these, so they are
        # removed again after a dry run or a failed import.
        self.written = []

        try:
            with transaction.atomic():
                if opts["license_pcs_only"]:
                    self.devices = {d.spiceworks_id: d for d in Device.objects.exclude(spiceworks_id=None)}
                    self.import_license_pcs({lic.spiceworks_id: lic for lic in
                                             SoftwareLicense.objects.exclude(spiceworks_id=None)})
                    if opts["dry_run"]:
                        transaction.set_rollback(True)
                elif opts["notes_only"]:
                    self.users = self.existing_users()
                    self.devices = {d.spiceworks_id: d for d in Device.objects.exclude(spiceworks_id=None)}
                    self.import_device_notes()
                    if opts["dry_run"]:
                        transaction.set_rollback(True)
                else:
                    self.import_all(opts)
        except BaseException:
            self.remove_written()
            raise
        if opts["dry_run"]:
            self.remove_written()
        self.report(opts)

    def import_all(self, opts):
        self.users = self.import_users()
        self.devices = self.import_devices()
        self.import_deleted_devices()
        self.import_device_details()
        self.import_device_notes()
        self.import_device_files()
        self.import_agents()
        self.import_licenses()
        self.import_tickets()
        # New tickets must number after the highest imported one.
        with connection.cursor() as cur:
            for sql in connection.ops.sequence_reset_sql(no_style(), [Ticket]):
                cur.execute(sql)
        if opts["dry_run"]:
            transaction.set_rollback(True)

    def report(self, opts):
        for key, n in sorted(self.stats.items()):
            self.stdout.write(f"  {key:<28} {n}")
        if self.comment_types:
            self.stdout.write("  comment_type values seen:")
            for ctype, n in self.comment_types.most_common():
                self.stdout.write(f"    {ctype!r:<26} {n}")
        self.stdout.write(self.style.SUCCESS("Dry run, rolled back." if opts["dry_run"] else "Import done."))

    # -- helpers -----------------------------------------------------------

    def remove_written(self):
        for name in self.written:
            default_storage.delete(name)
        if self.written:
            self.stdout.write(f"  removed {len(self.written)} files saved during the rolled-back run")
        self.written = []

    def rows(self, sql):
        return self.src.execute(sql).fetchall()

    def dt(self, value):
        if not value:
            return None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=self.tz)
        text = str(value).strip().removesuffix(" UTC")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            self.stats["unparsed timestamps"] += 1
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=self.tz)

    def d(self, value):
        parsed = self.dt(value)
        return parsed.date() if parsed else None

    @staticmethod
    def s(value, limit=255):
        return (str(value).strip() if value is not None else "")[:limit]


    @staticmethod
    def flag(value):
        """Rails 2.3 on SQLite writes booleans as 't'/'f', and 'f' is truthy."""
        return str(value).strip().lower() in ("t", "true", "1", "yes")

    @staticmethod
    def ip(value):
        try:
            return str(ipaddress.ip_address(str(value).strip())) if value else None
        except ValueError:
            return None

    @staticmethod
    def override(row, column):
        """Spiceworks keeps hand-edited values in b_<column>; they win."""
        keys = row.keys()
        manual = row[f"b_{column}"] if f"b_{column}" in keys else None
        return manual if manual not in (None, "") else row[column]

    # -- users -------------------------------------------------------------

    def import_users(self):
        # Spiceworks ids that were merged into another account (merge_users).
        mapping = {a.spiceworks_id: a.user for a in SpiceworksAlias.objects.select_related("user")}
        for r in self.rows("SELECT * FROM users"):
            if r["id"] in mapping:
                self.stats["users via merge alias"] += 1
                continue
            email = self.s(r["email"], 254).lower()
            user = User.objects.filter(spiceworks_id=r["id"]).first()
            if user is None:
                username = email or f"sw-user-{r['id']}"
                if User.objects.filter(username=username).exists():
                    username = f"{username}-sw{r['id']}"
                user = User(username=username, spiceworks_id=r["id"])
                user.set_unusable_password()
                self.stats["users created"] += 1
            else:
                self.stats["users updated"] += 1
            user.email = email
            user.first_name = self.s(r["first_name"], 150)
            user.last_name = self.s(r["last_name"], 150)
            user.display_name = self.s(r["display_name"])
            user.title = self.s(r["title"])
            user.department = self.s(r["department"])
            user.location = self.s(r["location"])
            user.office_phone = self.s(r["office_phone"], 64)
            user.cell_phone = self.s(r["cell_phone"], 64)
            user.role = ROLE_MAP.get(r["role"], User.Role.END_USER)
            user.is_staff = user.role != User.Role.END_USER
            user.is_active = not r["disabled"]
            user.save()
            mapping[r["id"]] = user
        return mapping

    # -- inventory ---------------------------------------------------------

    def device_type(self, r):
        return type_named(self.s(self.override(r, "device_type"), 64))

    def custom_columns(self, rows):
        """Spiceworks custom attributes (c_* columns) we have no column for become custom
        fields. Kind from the data: all dates -> Date; all yes/no(/maybe) -> List; else Text."""
        found = {}
        for col in sorted({c for r in rows for c in r if c.startswith("c_")} - SPICEWORKS_COLUMNS_WE_USE):
            values = [self.s(r[col], 500) for r in rows if self.s(r[col])]
            if not values:
                continue
            name = SPICEWORKS_CUSTOM_NAMES.get(col) or col[2:].replace("_", " ").capitalize()
            if all(looks_like_date(v) for v in values):
                kind, choices = CustomField.Kind.DATE, ""
            elif {v.lower() for v in values} <= {"yes", "no", "maybe"}:
                kind, choices = CustomField.Kind.CHOICE, "Yes\nNo\nMaybe"
            else:
                kind, choices = CustomField.Kind.TEXT, ""
            found[col] = CustomField.objects.get_or_create(name=name[:64], defaults={"kind": kind, "choices": choices})[0]
        return found

    def custom_values(self, r, fields):
        values = {}
        for col, cf in fields.items():
            raw = self.s(r[col], 500)
            if not raw:
                continue
            if cf.kind == CustomField.Kind.DATE:
                parsed = self.d(raw)
                values[cf.key] = parsed.isoformat() if parsed else None
            elif cf.kind == CustomField.Kind.CHOICE:
                values[cf.key] = next((o for o in cf.options if o.lower() == raw.lower()), raw)
            else:
                values[cf.key] = raw
        return {k: v for k, v in values.items() if v is not None}

    def import_devices(self):
        mapping = {}
        rows = list(map(dict, self.rows("SELECT * FROM devices")))
        custom_fields = self.custom_columns(rows)
        for r in rows:
            memory = r["memory"]
            # Field was filled by more than one scanner over the years; treat
            # anything implausibly large for MB as bytes.
            if memory and memory > 4_000_000:
                memory //= 1024 * 1024
            site, where, stage = places.read(
                self.override(r, "location"), r.get("c_deployed_location"), has_person=bool(r["user_id"]))
            fields = dict(
                hostname=self.s(self.override(r, "name")) or f"device-{r['id']}",
                asset_type=self.device_type(r),
                is_virtual=self.flag(r["vm"]),
                manufacturer=self.s(self.override(r, "manufacturer")),
                model=self.s(self.override(r, "model")),
                serial_number=self.s(self.override(r, "serial_number")),
                asset_tag=self.s(self.override(r, "asset_tag")),
                smbios_uuid=self.s(r["uuid"], 64),
                os_name=self.s(r["operating_system"]),
                os_version=self.s(r["version"], 64),
                os_architecture=self.s(r["os_architecture"], 32),
                os_install_date=self.dt(r["install_date"]),
                cpu=self.s(r["processor_type"]),
                cpu_count=r["number_of_processors"] or None,
                memory_mb=memory or None,
                bios_version=self.s(r["bios_version"]),
                bios_date=self.d(r["bios_date"]),
                domain=self.s(r["domain"]),
                ip_address=self.ip(r["ip_address"]),
                mac_address=self.s(r["mac_address"], 64),
                current_user=self.s(r["current_user"] or r["windows_user"]),
                primary_user=self.users.get(r["user_id"]),
                site=Site.objects.get_or_create(name=site)[0] if site else None,
                location=self.s(where),
                notes=self.s(self.override(r, "description"), 10_000),
                purchase_date=self.d(r["c_purchase_date"]),
                purchase_price=round(r["c_purchase_price"], 2) if r["c_purchase_price"] else None,
                # Custom attributes the techs added in Spiceworks (c_* columns). .get(): an
                # install without one of them simply doesn't have the column.
                warranty_expires=self.d(r.get("c_warranty_expires")),
                purchase_order=self.s(r.get("c_purchase_order")),
                retired=self.s(r.get("c_is_retired")).upper() == "YES",
                retired_at=self.d(r.get("c_retired")),
                retired_notes=self.s(r.get("c_retired_notes")),
                last_boot_at=self.dt(r["last_boot_up_time"]),
                last_seen_at=self.dt(r["last_scan_time"] or r["online_at"]),
            )
            existing = Device.objects.filter(spiceworks_id=r["id"]).values_list("custom", flat=True).first()
            fields["custom"] = {**(existing or {}), **self.custom_values(r, custom_fields)}
            device, created = Device.objects.update_or_create(spiceworks_id=r["id"], defaults=fields)
            if stage and device.status_id is None and not device.retired:
                device.status = DeviceStatus.objects.filter(name__iexact=stage).first()
                if device.status:
                    device.save(update_fields=["status"])
            self.stats["devices created" if created else "devices updated"] += 1
            mapping[r["id"]] = device
        return mapping

    def has_table(self, name):
        return self.src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()

    def import_deleted_devices(self):
        """Devices deleted in Spiceworks come back as RETIRED devices: retired is our archive,
        and their invoices and old BitLocker key files would otherwise have nowhere to live.

        Three sources, best first:
          - activities 'device_destroyed' (log starts Nov 2017): real device id, name, type,
            who deleted it and when. The id is what the orphaned attachments point at.
          - deleted_devices: name, make, model, date. Its own id sequence (NOT the device id),
            so it only enriches the above by name + date. Rows the log doesn't cover get
            spiceworks_id = -<deleted_devices.id> to stay unique and re-importable.
          - attachments pointing at a device id nobody remembers: a placeholder device that
            holds the files.
        """
        self.deleted_devices = {}  # deleted_devices.id -> our retired Device (for ticket links)
        tombstones = {}  # (lower name, date) -> deleted_devices row
        if self.has_table("deleted_devices"):
            for r in self.rows("SELECT * FROM deleted_devices ORDER BY id"):
                tombstones[(self.s(r["name"]).lower(), str(r["deleted_on"] or "")[:10])] = r

        def keep(sw_id, **fields):
            fields.update(retired=True, last_seen_at=None)
            device, created = Device.objects.update_or_create(spiceworks_id=sw_id, defaults=fields)
            self.stats["deleted devices kept (retired)" if created else "deleted devices updated"] += 1
            return device

        if self.has_table("activities"):
            for r in self.rows("SELECT info, created_at FROM activities WHERE action = 'device_destroyed' ORDER BY id"):
                info = r["info"] or ""
                dev_id = re.search(r"^:device_id: (\d+)", info, re.M)
                if not dev_id or int(dev_id.group(1)) in self.devices:
                    continue
                field = lambda key: (m.group(1).strip().strip('"') if (m := re.search(rf"^:{key}: (.*)$", info, re.M)) else "")
                name, when = field("device_name"), self.dt(r["created_at"])
                tomb = tombstones.pop((name.lower(), str(r["created_at"])[:10]), None)
                by = field("by")
                device = self.devices[int(dev_id.group(1))] = keep(
                    int(dev_id.group(1)), hostname=name or f"device-{dev_id.group(1)}",
                    asset_type=type_named(field("device_type")),
                    manufacturer=self.s(tomb["manufacturer"]) if tomb else "",
                    model=self.s(tomb["model"]) if tomb else "",
                    retired_at=when.date() if when else None,
                    retired_notes=f"Deleted in Spiceworks{' by ' + by if by else ''}",
                )
                if tomb:
                    self.deleted_devices[tomb["id"]] = device

        for r in tombstones.values():
            when = self.dt(r["deleted_on"])
            self.deleted_devices[r["id"]] = keep(-r["id"], hostname=self.s(r["name"]) or f"deleted-{r['id']}",
                 manufacturer=self.s(r["manufacturer"]), model=self.s(r["model"]),
                 retired_at=when.date() if when else None, retired_notes="Deleted in Spiceworks")

        orphans = {}
        for r in self.rows("SELECT attachable_id, filename, created_at FROM attachments "
                           "WHERE attachable_type = 'Device' ORDER BY id"):
            if r["attachable_id"] not in self.devices:
                orphans.setdefault(r["attachable_id"], []).append(r)
        for dev_id, files in orphans.items():
            last = self.dt(files[-1]["created_at"])
            self.devices[dev_id] = keep(
                dev_id, hostname=f"spiceworks-device-{dev_id}",
                retired_at=None,
                retired_notes="Deleted in Spiceworks before 2017; only its files were left",
                notes="Spiceworks deleted this device and kept no name for it. Its files: "
                      + ", ".join(f["filename"] for f in files)
                      + (f" (last added {last.date():%b %Y})." if last else "."),
            )

    def import_device_details(self):
        for r in self.rows("SELECT * FROM disks"):
            device = self.devices.get(r["computer_id"])
            if not device:
                continue
            Disk.objects.update_or_create(
                device=device, name=self.s(r["name"], 64) or "?",
                defaults=dict(
                    volume_name=self.s(r["volume_name"]),
                    file_system=self.s(r["file_system"], 32),
                    size_bytes=int(r["size"]) if r["size"] else None,
                    free_bytes=int(r["free_space"]) if r["free_space"] else None,
                ),
            )
            self.stats["disks"] += 1

        NetworkAdapter.objects.filter(device__spiceworks_id__isnull=False).delete()
        for r in self.rows("SELECT * FROM network_adapters"):
            device = self.devices.get(r["computer_id"])
            if not device:
                continue
            NetworkAdapter.objects.create(
                device=device,
                name=self.s(r["description"] or r["name"]) or "adapter",
                mac_address=self.s(r["mac_address"], 64),
                ip_addresses=self.s(r["ip_addresses"] or r["ip_address"], 512),
                gateway=self.s(r["gateway"]),
                dns_servers=self.s(r["dns_servers"], 512),
                dhcp_enabled=None if r["dhcp_enabled"] is None else self.flag(r["dhcp_enabled"]),
            )
            self.stats["network adapters"] += 1

        software = self.software = {}
        for r in self.rows("SELECT * FROM software"):
            name = self.s(r["display_name"] or r["name"]) or f"software-{r['id']}"
            software[r["id"]], _ = Software.objects.get_or_create(name=name, vendor=self.s(r["vendor"]))
        self.stats["software titles"] = len(set(sw.pk for sw in software.values()))

        for r in self.rows("SELECT * FROM software_installations"):
            device, sw = self.devices.get(r["computer_id"]), software.get(r["software_id"])
            if not (device and sw):
                continue
            SoftwareInstall.objects.update_or_create(
                device=device, software=sw, version=self.s(r["version"], 128),
                defaults=dict(
                    install_date=self.d(r["install_date"]),
                    install_location=self.s(r["install_location"], 512),
                ),
            )
            self.stats["software installs"] += 1

    def existing_users(self):
        """Spiceworks user id -> Omnarius user, without touching the users (--notes-only)."""
        mapping = {u.spiceworks_id: u for u in User.objects.exclude(spiceworks_id=None)}
        mapping.update({a.spiceworks_id: a.user for a in SpiceworksAlias.objects.select_related("user")})
        return mapping

    def import_device_notes(self):
        """The device Notes tab: one running log per device, kept as one dated note under
        whoever last saved it. Re-running updates the text; notes added in Omnarius stay."""
        for r in self.rows("SELECT * FROM notes WHERE noteable_type = 'Device' ORDER BY id"):
            device = self.devices.get(r["noteable_id"])
            text = (r["body"] or "").replace("\r\n", "\n").strip()
            if device is None or not text:
                self.stats["device notes skipped"] += 1
                continue
            _, created = DeviceNote.objects.update_or_create(spiceworks_id=r["id"], defaults=dict(
                # In full: MAX_LENGTH is for notes typed here, and this is years of log in one row.
                device=device, text=text, by=self.users.get(r["user_id"]),
                at=self.dt(r["updated_at"]) or self.dt(r["created_at"]) or timezone.now()))
            self.stats["device notes created" if created else "device notes updated"] += 1

    def import_device_files(self):
        """Spiceworks' generic attachments table. Only Device files are still
        in use (warranty docs, BitLocker keys); the rest is counted and left
        in the archived DB."""
        for r in self.rows("SELECT * FROM attachments ORDER BY id"):
            device = self.devices.get(r["attachable_id"]) if r["attachable_type"] == "Device" else None
            if device is None:
                self.stats[f"files skipped ({r['attachable_type']})"] += 1
                continue
            if DeviceFile.objects.filter(spiceworks_id=r["id"]).exists():
                continue
            if not self.uploads:
                self.stats["device files skipped (no --uploads)"] += 1
                continue
            # Mirrors Attachment#full_filename in Spiceworks.
            src = self.upload_path("Device", r["attachable_id"], f"{r['id']}-{r['filename']}")
            if src is None or not src.is_file():
                self.stats["device files missing on disk"] += 1
                continue
            with src.open("rb") as fh:
                name = display_name(r["filename"])
                df = DeviceFile(
                    device=device, filename=name, description=self.s(r["description"]),
                    content_type=self.s(r["content_type"]), size=src.stat().st_size,
                    uploaded_by=self.users.get(r["user_id"]), spiceworks_id=r["id"],
                )
                df.file.save(safe_filename(name), File(fh), save=True)
                self.written.append(df.file.name)
            if created := self.dt(r["created_at"]):
                DeviceFile.objects.filter(pk=df.pk).update(created_at=created)
            self.stats["device files"] += 1

    def import_agents(self):
        """Spiceworks agents become pre-approved Agent rows, so after the DNS
        cutover they keep reporting without anyone clicking Approve. Their
        uuid is the PC's serial number; Spiceworks matched them to devices by
        name, and so do we (serial as the tiebreaker)."""
        by_name, by_serial = {}, {}
        for r in self.rows("SELECT id, name, serial_number, last_scan_time FROM devices ORDER BY last_scan_time"):
            device = self.devices.get(r["id"])
            if device:
                by_name[(r["name"] or "").lower()] = device
                if r["serial_number"]:
                    by_serial[r["serial_number"].lower()] = device
        for r in self.rows("SELECT * FROM remote_collectors WHERE type = 'RemoteAgent'"):
            if not r["uuid"]:
                continue
            live = self.flag(r["enabled"]) and self.flag(r["authorized"]) and not self.flag(r["pending_deletion"])
            device = by_name.get((r["name"] or "").lower()) or by_serial.get(r["uuid"].lower())
            agent, created = Agent.objects.update_or_create(
                kind=Agent.Kind.SPICEWORKS, uid=self.s(r["uuid"], 128),
                defaults=dict(
                    hostname=self.s(r["name"]), agent_version=self.s(r["version"], 32),
                    public_key=r["public_key"] or "", last_contact_at=self.dt(r["last_contact"]),
                ),
                # A tech's later approve/reject and device choice survive re-imports.
                create_defaults=dict(
                    hostname=self.s(r["name"]), agent_version=self.s(r["version"], 32),
                    public_key=r["public_key"] or "", last_contact_at=self.dt(r["last_contact"]),
                    status=Agent.Status.APPROVED if live else Agent.Status.REJECTED,
                    device=device, serial_number=self.s(r["uuid"]),
                ),
            )
            if created and (created_at := self.dt(r["created_at"])):
                Agent.objects.filter(pk=agent.pk).update(enrolled_at=created_at)
            self.stats["spiceworks agents" + ("" if device else " (no device match)")] += 1

    def import_licenses(self):
        licenses = {}
        for r in self.rows("SELECT * FROM software_licenses"):
            # IndividualLicense is always one seat; a VolumeLicense of -1 is unlimited.
            volume = r["type"] == "VolumeLicense"
            seats = r["seat_limit"] if volume else 1
            lic, _ = SoftwareLicense.objects.update_or_create(
                spiceworks_id=r["id"],
                defaults=dict(key=r["key"] or "", is_volume=volume,
                              seat_limit=seats if seats and seats > 0 else None),
            )
            licenses[r["id"]] = lic
            self.stats["software licenses"] += 1
        for r in self.rows("SELECT * FROM license_software_relations"):
            lic, sw = licenses.get(r["software_license_id"]), self.software.get(r["software_id"])
            if lic and sw:
                lic.software.add(sw)
                self.stats["license-software links"] += 1
        self.import_license_pcs(licenses)

    def import_license_pcs(self, licenses):
        """Which PC each key is on: Spiceworks kept it on the installed copy of the software."""
        for r in self.rows("SELECT DISTINCT software_license_id, computer_id FROM software_installations "
                           "WHERE software_license_id IS NOT NULL"):
            lic, device = licenses.get(r["software_license_id"]), self.devices.get(r["computer_id"])
            if lic and device:
                lic.devices.add(device)
                self.stats["license-PC links"] += 1
            else:
                self.stats["license-PC links (no match)"] += 1

    # -- helpdesk ----------------------------------------------------------

    def import_tickets(self):
        tickets = {}
        categories = {}
        for r in self.rows("SELECT * FROM tickets ORDER BY id"):
            created = self.dt(r["created_at"])
            category = None
            if name := self.s(r["category"]):
                if name not in categories:
                    categories[name], _ = Category.objects.get_or_create(name=name)
                category = categories[name]
            creator = self.users.get(r["created_by"])
            status = r["status"] if r["status"] in Ticket.Status.values else Ticket.Status.OPEN
            priority = r["priority"] if r["priority"] in Ticket.Priority.values else Ticket.Priority.MEDIUM
            # Keep the Spiceworks ticket number as our id: people quote "#5261".
            fields = dict(
                summary=self.s(r["summary"]) or "(no summary)",
                description=r["description"] or "",
                status=status,
                priority=priority,
                category=category,
                source=Ticket.Source.IMPORT,
                requester=creator,
                created_by=creator,
                assignee=self.users.get(r["assigned_to"]),
                closed_at=self.dt(r["closed_at"]),
                due_at=self.dt(r["due_at"]),
                first_response_at=(created + timedelta(seconds=r["first_response_secs"])
                                   if created and r["first_response_secs"] else None),
                external_ref=self.s(r["email_message_id"], 512),
            )
            ticket, was_created = Ticket.objects.update_or_create(
                spiceworks_id=r["id"], defaults=fields, create_defaults={**fields, "id": r["id"]},
            )
            # auto_now / auto_now_add ignore assigned values, so restore the
            # original timestamps with a direct UPDATE.
            Ticket.objects.filter(pk=ticket.pk).update(
                created_at=created or ticket.created_at,
                updated_at=self.dt(r["updated_at"]) or created or ticket.updated_at,
            )
            self.stats["tickets created" if was_created else "tickets updated"] += 1
            tickets[r["id"]] = ticket

        for r in self.rows("SELECT * FROM comments ORDER BY id"):
            ticket = tickets.get(r["ticket_id"])
            if not ticket:
                self.stats["orphan comments skipped"] += 1
                continue
            self.comment_types[r["comment_type"]] += 1
            comment, _ = Comment.objects.update_or_create(
                spiceworks_id=r["id"],
                defaults=dict(
                    ticket=ticket,
                    author=self.users.get(r["created_by"]),
                    body=r["body"] or "",
                    is_public=self.flag(r["is_public"]),
                    kind=self.comment_kind(r),
                ),
            )
            if created := self.dt(r["created_at"]):
                Comment.objects.filter(pk=comment.pk).update(created_at=created)
            self.stats["comments"] += 1
            if r["attachment_name"] or r["attachment_location"]:
                self.import_attachment(r, ticket, comment)

        for r in self.rows("SELECT * FROM ticket_involvements"):
            ticket, user = tickets.get(r["ticket_id"]), self.users.get(r["user_id"])
            if ticket and user:
                ticket.watchers.add(user)
                self.stats["watchers"] += 1

        for r in self.rows("SELECT id, parent_id, master_ticket_id FROM tickets"):
            parent, master = tickets.get(r["parent_id"]), tickets.get(r["master_ticket_id"])
            if parent or master:
                Ticket.objects.filter(pk=tickets[r["id"]].pk).update(parent=parent, merged_into=master)
                self.stats["subtickets / merges linked"] += 1

        for r in self.rows("SELECT * FROM ticket_work"):
            ticket = tickets.get(r["ticket_id"])
            if not ticket or not r["time_spent"]:
                continue
            entry, _ = TimeEntry.objects.update_or_create(
                spiceworks_id=r["id"],
                defaults=dict(ticket=ticket, user=self.users.get(r["user_id"]), seconds=int(r["time_spent"])),
            )
            if created := self.dt(r["created_at"]):
                TimeEntry.objects.filter(pk=entry.pk).update(created_at=created)
            self.stats["time entries"] += 1

        for r in self.rows("SELECT * FROM inventory_ticket_relations"):
            # Deleting a device in Spiceworks re-points its links at the deleted_devices row.
            source = {"Device": self.devices, "DeletedDevice": self.deleted_devices}.get(r["inventory_item_type"], {})
            ticket, device = tickets.get(r["ticket_id"]), source.get(r["inventory_item_id"])
            if ticket and device:
                ticket.devices.add(device)
                self.stats["ticket-device links"] += 1
            else:
                self.stats[f"ticket links skipped ({r['inventory_item_type']})"] += 1

    def comment_kind(self, r):
        kind = COMMENT_KINDS.get(r["comment_type"], Comment.Kind.EVENT)
        if kind == Comment.Kind.COMMENT and SYSTEM_LINE.match((r["body"] or "").strip()):
            self.stats["auto replies -> events"] += 1
            return Comment.Kind.EVENT
        return kind

    def upload_path(self, kind, owner_id, filename):
        """<uploads>/<kind>/<id>/<filename>, or None if the database's values would point
        anywhere else (an id that isn't a number, a name with a path in it, a link out)."""
        name = str(filename or "").replace("\\", "/").split("/")[-1]
        if not str(owner_id).isdigit() or name in ("", ".", "..") or "\x00" in name:
            self.stats["files with an unsafe path skipped"] += 1
            return None
        root = self.uploads.resolve()
        path = (root / kind / str(owner_id) / name).resolve()
        if not path.is_relative_to(root):
            self.stats["files with an unsafe path skipped"] += 1
            return None
        return path

    def import_attachment(self, r, ticket, comment):
        """Mirror Comment#attachment_location in Spiceworks:
        <uploads>/Ticket/<ticket id>/<basename of old location | "<comment id>-<name>">."""
        if Attachment.objects.filter(comment=comment).exists():
            return
        if r["attachment_location"]:
            filename = str(r["attachment_location"]).replace("\\", "/").split("/")[-1]
        else:
            filename = f"{r['id']}-{r['attachment_name']}"
        name = display_name(r["attachment_name"] or filename)
        if not self.uploads:
            self.stats["attachments skipped (no --uploads)"] += 1
            return
        src = self.upload_path("Ticket", r["ticket_id"], filename)
        if src is None or not src.is_file():
            self.stats["attachments missing on disk"] += 1
            return
        with src.open("rb") as fh:
            attachment = Attachment(
                ticket=ticket, comment=comment, filename=name,
                content_type=self.s(r["attachment_content_type"]),
                size=src.stat().st_size, uploaded_by=comment.author,
            )
            attachment.file.save(safe_filename(name), File(fh), save=True)
            self.written.append(attachment.file.name)
        self.stats["attachments"] += 1
