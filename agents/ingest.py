"""
Apply an inventory snapshot to a Device. Both agent protocols translate
what they receive into this one shape first:

    {
      "computer": {hostname, manufacturer, model, serial_number, smbios_uuid,
                   os_name, os_version, os_build, os_architecture, os_install_date,
                   cpu, cpu_count, memory_mb, bios_version, bios_date, domain,
                   ip_address, mac_address, current_user, last_boot_at},
      "disks":    [{name, volume_name, file_system, size_bytes, free_bytes, bitlocker}],
      "adapters": [{name, mac_address, ip_addresses, gateway, dns_servers, dhcp_enabled}],
      "software": [{name, vendor, version, install_date, install_location}],
      "bitlocker_keys": [{drive, protector_id, ciphertext, key_id}],  (encrypted on the PC)
      "facts":    {anything else, merged key by key into Device.facts},
    }

Every section is optional; a missing section leaves that part of the device
alone, a present one replaces it. Blank computer values never overwrite
what is there, and techs' own fields (location, notes, primary user,
purchase info) are never touched.
"""

import ipaddress
import json
import logging
import re
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone

from django.db import models, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from inventory import vault
from inventory.models import Device, Disk, NetworkAdapter, RecoveryKey, Software, SoftwareInstall
from inventory.types import computer_type

log = logging.getLogger(__name__)

# What one report may carry. A real PC is far under all of these; they stop a broken or
# hostile agent from filling the database or the device page.
LIST_LIMITS = {"disks": 64, "adapters": 64, "software": 5000, "bitlocker_keys": 64}
FACTS_MAX_KEYS = 200
FACT_MAX_BYTES = 64 * 1024        # one fact (a key's value) as JSON
FACTS_MAX_BYTES = 512 * 1024      # all of a device's facts together

COMPUTER_FIELDS = (
    "hostname", "manufacturer", "model", "serial_number", "smbios_uuid",
    "os_name", "os_version", "os_build", "os_architecture", "os_install_date",
    "cpu", "cpu_count", "memory_mb", "bios_version", "bios_date", "domain",
    "ip_address", "mac_address", "current_user", "last_boot_at",
)


def blank(value):
    return value is None or (isinstance(value, str) and value.strip() in ("", "~", "null"))


def to_datetime(value):
    if blank(value):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        dt = parse_datetime(text.replace("/", "-"))
        if dt is None:
            d = to_date(text)
            dt = datetime(d.year, d.month, d.day) if d else None
    if dt is None:
        return None
    # Agents without an offset report the PC's local time, which is ours.
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt


def to_date(value):
    if blank(value):
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip().replace("/", "-")
    if len(text) == 8 and text.isdigit():  # yyyyMMdd, as Windows writes InstallDate
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return parse_date(text[:10])
    except ValueError:
        return None


def to_int(value):
    if blank(value):
        return None
    try:
        return int(float(str(value).strip()))
    except (ValueError, OverflowError):  # "abc", "inf", "1e999"
        return None


# The range each integer column holds in PostgreSQL; outside it the save would fail.
INT_RANGES = (
    (models.PositiveSmallIntegerField, 0, 2**15 - 1), (models.SmallIntegerField, -2**15, 2**15 - 1),
    (models.PositiveBigIntegerField, 0, 2**63 - 1), (models.BigIntegerField, -2**63, 2**63 - 1),
    (models.PositiveIntegerField, 0, 2**31 - 1), (models.IntegerField, -2**31, 2**31 - 1),
)


def to_bool(value):
    if blank(value):
        return None
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def to_ip(value):
    if blank(value):
        return None
    try:
        return str(ipaddress.ip_address(str(value).split(",")[0].strip()))
    except ValueError:
        return None


def strip_nul(value):
    """Drop NUL characters everywhere in agent data. Some registry values (software
    versions, publishers) end in a stray \\0, and PostgreSQL refuses NUL in text and
    jsonb, which failed the whole report."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {strip_nul(k): strip_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_nul(v) for v in value]
    return value


def clean_field(model, name, value):
    """Coerce an agent-supplied value to what the model field accepts."""
    field = model._meta.get_field(name)
    if isinstance(field, models.GenericIPAddressField):
        return to_ip(value)
    if isinstance(field, models.DateTimeField):
        return to_datetime(value)
    if isinstance(field, models.DateField):
        return to_date(value)
    if isinstance(field, models.BooleanField):
        return to_bool(value)
    if isinstance(field, models.IntegerField):  # every integer field is one
        number = to_int(value)
        low, high = next((lo, hi) for kind, lo, hi in INT_RANGES if isinstance(field, kind))
        return number if number is None or low <= number <= high else None
    if blank(value):
        return ""
    text = str(value).strip()
    return text[: field.max_length] if field.max_length else text


def _row(model, data, names):
    return {n: clean_field(model, n, data.get(n)) for n in names if n in data}


def _json_size(value):
    try:
        return len(json.dumps(value))
    except (TypeError, ValueError):
        return FACTS_MAX_BYTES + 1  # can't be stored as JSON: too big, as far as we care


def shape(snapshot):
    """A report as apply_snapshot expects it: each section the right kind (a dict, or a list
    of dicts), lists capped, facts capped in number and size. Anything else is dropped,
    so a broken agent's report can't fail with a 500 or bloat the device."""
    if not isinstance(snapshot, dict):
        return {}
    out = {}
    for key in ("computer", "facts"):
        if isinstance(snapshot.get(key), dict):
            out[key] = snapshot[key]
    for key, limit in LIST_LIMITS.items():
        if isinstance(snapshot.get(key), list):  # anything else: left out, so nothing is wiped
            items = snapshot[key]
            if len(items) > limit:
                log.warning("agent report: %s had %s entries; kept the first %s", key, len(items), limit)
            out[key] = [i for i in items[:limit] if isinstance(i, dict)]
    if "facts" in out:
        facts = {}
        for key, value in out["facts"].items():
            if not isinstance(key, str) or len(key) > 100 or len(facts) >= FACTS_MAX_KEYS:
                continue
            if _json_size(value) > FACT_MAX_BYTES:
                log.warning("agent report: fact %r over %s bytes, dropped", key[:100], FACT_MAX_BYTES)
                continue
            facts[key] = value
        out["facts"] = facts
    return out


@transaction.atomic
def apply_snapshot(device, snapshot, *, seen_at=None):
    snapshot = shape(snapshot)
    # The device was loaded when the request began. Lock and re-read it, then write only
    # what the agent reports: a tech's edit in the meantime (retired, status, owner,
    # purchase details) must survive.
    Device.objects.select_for_update().filter(pk=device.pk).first()
    device.refresh_from_db()
    computer = snapshot.get("computer") or {}
    changed = ["last_seen_at", "updated_at"]
    for name in COMPUTER_FIELDS:
        if name in computer and not blank(computer[name]):
            value = clean_field(Device, name, computer[name])
            if value not in (None, ""):
                setattr(device, name, value)
                changed.append(name)
    if snapshot.get("facts"):
        old = device.facts if isinstance(device.facts, dict) else {}
        facts = {**old, **clean_timelines(snapshot["facts"])}
        if len(facts) > FACTS_MAX_KEYS or _json_size(facts) > FACTS_MAX_BYTES:
            # Only what was already known, updated; no new keys past the limits.
            facts = {k: v for k, v in facts.items() if k in old}
            if _json_size(facts) > FACTS_MAX_BYTES:
                facts = old
            log.warning("device %s: facts over the limits; new keys not kept", device.pk)
        device.facts = facts
        changed.append("facts")
        if isinstance(snapshot["facts"].get("virtual"), bool):  # both agents report it
            device.is_virtual = snapshot["facts"]["virtual"]
            changed.append("is_virtual")
    if device.asset_type_id is None:
        # Laptop / Desktop / Server from the chassis. Only while unclassified: a tech's choice stands.
        device.asset_type = computer_type((device.facts or {}).get("chassis"), device.is_virtual)
        changed.append("asset_type")
    device.last_seen_at = seen_at or timezone.now()
    device.save(update_fields=changed)

    if "disks" in snapshot:
        keep = []
        for disk in snapshot["disks"] or []:
            values = _row(Disk, disk, ("volume_name", "file_system", "size_bytes", "free_bytes", "bitlocker"))
            name = clean_field(Disk, "name", disk.get("name")) or "?"
            Disk.objects.update_or_create(device=device, name=name, defaults=values)
            keep.append(name)
        device.disks.exclude(name__in=keep).delete()

    if "adapters" in snapshot:
        device.adapters.all().delete()
        NetworkAdapter.objects.bulk_create(
            NetworkAdapter(
                device=device,
                **_row(NetworkAdapter, a, ("mac_address", "ip_addresses", "gateway", "dns_servers", "dhcp_enabled")),
                name=clean_field(NetworkAdapter, "name", a.get("name")) or "adapter",
            )
            for a in snapshot["adapters"] or []
        )

    if "software" in snapshot:
        installs = {}
        titles = {}
        for item in snapshot["software"] or []:
            name = clean_field(Software, "name", item.get("name"))
            if not name:
                continue
            vendor = clean_field(Software, "vendor", item.get("vendor"))
            if (name, vendor) not in titles:
                titles[name, vendor], _ = Software.objects.get_or_create(name=name, vendor=vendor)
            version = clean_field(SoftwareInstall, "version", item.get("version"))
            # unique_together (device, software, version): the same title listed
            # twice (32- and 64-bit uninstall keys) collapses to one row.
            installs[titles[name, vendor].pk, version] = SoftwareInstall(
                device=device, software=titles[name, vendor], version=version,
                install_date=to_date(item.get("install_date")),
                install_location=clean_field(SoftwareInstall, "install_location", item.get("install_location")),
            )
        before = {}
        for i in device.software.select_related("software"):
            if CLICK_TO_RUN_OFFICE.match(i.software.name) and i.version:
                before.setdefault(i.software.name, set()).add(i.version)
        device.software.all().delete()
        SoftwareInstall.objects.bulk_create(installs.values())
        after = {}
        for i in installs.values():
            if CLICK_TO_RUN_OFFICE.match(i.software.name) and i.version:
                after.setdefault(i.software.name, set()).add(i.version)
        note_office_updates(device, before, after, device.last_seen_at)

    if "bitlocker_keys" in snapshot:
        store_recovery_keys(device, snapshot["bitlocker_keys"] or [], device.last_seen_at)


# Click-to-Run Office (Microsoft 365 Apps; Office 2019 and later) updates itself, outside
# Windows Update history, so the timeline would never show it. Its uninstall entry ends in a
# language ("Microsoft 365 Apps for business - en-us"); MSI Office's (2016 and older) doesn't,
# and those updates do come through Windows Update.
CLICK_TO_RUN_OFFICE = re.compile(r"^(Microsoft 365|Microsoft Office|Office)\b.* - [a-z]{2}(-[a-z]{2,4})+$", re.I)
SOFTWARE_UPDATES_KEPT = timedelta(days=30)


def note_office_updates(device, before, after, seen_at):
    """A version change between two reports goes in facts.software_updates for the timeline.
    Only the report that noticed it is known, not the minute it installed. before/after map
    a product name to the set of versions listed (a stale uninstall entry can add a second)."""
    changes = {}
    for name, versions in after.items():
        old, new = before.get(name, set()) - versions, versions - before.get(name, set())
        if old and new:
            # Language packs move with the main product: one row per version step.
            changes.setdefault((", ".join(sorted(old)), ", ".join(sorted(new))), []).append(name)
    cutoff = seen_at - SOFTWARE_UPDATES_KEPT
    stored = (device.facts or {}).get("software_updates")
    stored = stored if isinstance(stored, list) else []
    kept = []
    for u in stored:
        at = timeline_time(u.get("at")) if isinstance(u, dict) else None
        if at and datetime.fromisoformat(at) >= cutoff:
            kept.append(u)
    new = [{"at": seen_at.astimezone(dt_timezone.utc).isoformat(), "name": min(names, key=len), "from": old, "to": version}
           for (old, version), names in changes.items()]
    result = (new + kept)[:20]
    if result != stored:  # also prunes old rows when Office hasn't changed
        device.facts = {**(device.facts or {}), "software_updates": result}
        device.save(update_fields=["facts"])


PROTECTOR_ID = re.compile(r"^\{[0-9A-Fa-f-]{36}\}$")
CIPHERTEXT = re.compile(r"^[A-Za-z0-9+/=]{100,1024}$")


def store_recovery_keys(device, keys, seen_at):
    """Add new recovery keys, refresh the ones still reported, and mark the
    rest as no longer current. Nothing is ever deleted."""
    seen = []
    for k in keys:
        protector, ciphertext = str(k.get("protector_id") or ""), str(k.get("ciphertext") or "")
        if not (PROTECTOR_ID.match(protector) and CIPHERTEXT.match(ciphertext)):
            continue
        key_id = str(k.get("key_id") or "")[:32]
        if not vault.ciphertext_ok(ciphertext, key_id):
            continue  # garbage, or for a vault we don't have: storing it would block a good one
        protector = protector.upper()
        key, created = RecoveryKey.objects.get_or_create(
            device=device, protector_id=protector,
            defaults={"volume": str(k.get("drive") or "")[:16], "ciphertext": ciphertext,
                      "vault_key_id": key_id, "last_seen_at": seen_at},
        )
        if not created:
            key.last_seen_at, key.current = seen_at, True
            key.volume = str(k.get("drive") or key.volume)[:16]
            fields = ["last_seen_at", "current", "volume"]
            if not vault.ciphertext_ok(key.ciphertext, key.vault_key_id):
                # Repair a stored key that could never be decrypted (stored before this check).
                key.ciphertext, key.vault_key_id = ciphertext, key_id
                fields += ["ciphertext", "vault_key_id"]
            key.save(update_fields=fields)
        seen.append(protector)
    device.recovery_keys.filter(current=True).exclude(protector_id__in=seen).update(current=False)


# "Updates and restarts" (agent 1.0.16+): kept to the fields the device page shows, and capped,
# so a misbehaving agent can't grow Device.facts without bound.
TIMELINE_FIELDS = {
    "update_history": ("at", "title", "kb", "operation", "result", "hresult", "count"),
    "power_events": ("at", "kind", "detail"),
}
TIMELINE_MAX_ROWS = 100
TIMELINE_MAX_TEXT = 300


def timeline_time(value):
    """UTC ISO text for a real, timezone-aware datetime; None for anything else."""
    try:
        at = parse_datetime(str(value or ""))
    except (ValueError, OverflowError):
        return None
    if at is None or at.tzinfo is None:
        return None
    return at.astimezone(dt_timezone.utc).isoformat()


def clean_timelines(facts):
    facts = dict(facts)
    # Server-made (note_office_updates): an agent may not set or wipe it.
    facts.pop("software_updates", None)
    for key, fields in TIMELINE_FIELDS.items():
        if key not in facts:
            continue
        rows = facts[key] if isinstance(facts[key], list) else []
        cleaned = []
        for row in rows[:TIMELINE_MAX_ROWS]:
            at = timeline_time(row.get("at")) if isinstance(row, dict) else None
            if at is None:
                continue
            cleaned.append({f: str(row[f])[:TIMELINE_MAX_TEXT] for f in fields if row.get(f) not in (None, "")} | {"at": at})
        facts[key] = cleaned
    return facts


def merge_snapshot(base, update):
    """Combine partial snapshots (Spiceworks sends Computer and the rest in
    separate posts) while an agent waits for approval."""
    merged, update = shape(base), shape(update)
    for key, value in update.items():
        if key in ("computer", "facts"):
            merged[key] = {**merged.get(key, {}), **value}
        else:
            merged[key] = value
    return merged
