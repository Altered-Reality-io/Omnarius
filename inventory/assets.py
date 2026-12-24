"""Who has what: attaching accessories to computers, assigning people, and the history
both leave behind. Views call these instead of setting the fields themselves, so every
change is recorded the same way (see DeviceEvent)."""

import re
from datetime import date

from django.db import transaction
from django.db.models import Q
from django.template.defaultfilters import pluralize
from django.utils import timezone

from .models import AssetType, CustomField, Device, DeviceEvent, DeviceNote, DeviceStatus, Site

E = DeviceEvent.Kind


class AttachError(ValueError):
    pass


class BulkError(ValueError):
    pass


def log(device, kind, by=None, **fields):
    return DeviceEvent.objects.create(device=device, kind=kind, by=by, **fields)


def check_attach(item, computer):
    if not computer.is_computer:
        raise AttachError(f"{computer} isn't a computer.")
    if item.is_computer:
        raise AttachError(f"{item} is a computer itself; only monitors, docks and other accessories attach.")
    if item.pk == computer.pk:
        raise AttachError("An asset can't attach to itself.")
    if item.retired or computer.retired:
        raise AttachError("Retired assets can't be attached.")


def _set_person(device, person, by, via=None):
    """Assign without touching anything else on the row; log it. Returns True if it changed."""
    if device.primary_user_id == (person.pk if person else None):
        return False
    device.primary_user = person
    Device.objects.filter(pk=device.pk).update(primary_user=person)
    detail = f"with {via}" if via else ""
    if person:
        log(device, E.ASSIGNED, by, person=person, detail=detail)
    else:
        log(device, E.UNASSIGNED, by, detail=detail)
    return True


@transaction.atomic
def attach(item, computer, by=None):
    """Attach an accessory to a computer. It takes the computer's person, if the computer has one."""
    check_attach(item, computer)
    if item.attached_to_id == computer.pk:
        return
    if item.attached_to_id:
        log(item, E.DETACHED, by, other=item.attached_to)
    item.attached_to = computer
    Device.objects.filter(pk=item.pk).update(attached_to=computer)
    log(item, E.ATTACHED, by, other=computer)
    if computer.primary_user_id:
        _set_person(item, computer.primary_user, by, via=computer)


@transaction.atomic
def detach(item, by=None):
    """Detach it; it keeps its person (a spare monitor someone took home)."""
    if not item.attached_to_id:
        return
    log(item, E.DETACHED, by, other=item.attached_to)
    item.attached_to = None
    Device.objects.filter(pk=item.pk).update(attached_to=None)


@transaction.atomic
def assign(device, person, by=None):
    """Give a device to someone (None = nobody). Everything attached goes along.
    An accessory given to someone other than its computer's person leaves that computer.
    Returns the attached items that moved with it."""
    if device.attached_to_id:
        computers_person = Device.objects.filter(pk=device.attached_to_id).values_list("primary_user_id", flat=True).first()
        if computers_person != (person.pk if person else None):
            detach(device, by)
    _set_person(device, person, by)
    moved = []
    for item in device.attached.filter(retired=False):
        if _set_person(item, person, by, via=device):
            moved.append(item)
    return moved


@transaction.atomic
def record_edit(device, before, by=None):
    """After the edit form saved: log what changed and carry it through.
    `before` is the Device as it was loaded (a copy taken before the form ran)."""
    moved = []
    if before.primary_user_id != device.primary_user_id:
        # The form already wrote the person; put the old one back so assign() logs and cascades.
        device.primary_user, new = before.primary_user, device.primary_user
        moved = assign(device, new, by)
    if before.asset_type_id != device.asset_type_id:
        log(device, E.TYPE, by, detail=f"{before.asset_type or 'Unclassified'} → {device.asset_type or 'Unclassified'}")
        if device.is_computer and device.attached_to_id:
            detach(device, by)  # it became a computer: computers don't attach to computers
    if before.status_id != device.status_id:
        record_status(device, before.status, by)
    if before.site_id != device.site_id:
        record_site(device, before.site, by)
    if before.retired != device.retired:
        record_retired(device, by)
    return moved


def record_status(device, old, by=None):
    log(device, E.STATUS, by, detail=f"{old or 'No status'} → {device.status or 'No status'}")


def record_site(device, old, by=None):
    log(device, E.LOCATION, by, detail=f"{old or 'Not set'} → {device.site or 'Not set'}")


def record_retired(device, by=None):
    """Retiring an accessory detaches it; retiring a computer lets go of what was attached
    (those keep their person: the monitors usually stay on the desk)."""
    if device.retired:
        log(device, E.RETIRED, by, detail=device.retired_notes)
        detach(device, by)
        for item in device.attached.all():
            detach(item, by)
    else:
        log(device, E.RESTORED, by)


def history(device):
    """Its own events, plus attach/detach events of things that went with it."""
    return (DeviceEvent.objects.filter(Q(device=device) | Q(other=device, kind__in=(E.ATTACHED, E.DETACHED)))
            .select_related("device", "by", "person", "other"))


def attachable(computer, words=()):
    """Accessories that could attach to this computer: the person's own loose ones first."""
    qs = (Device.objects.filter(retired=False).exclude(pk=computer.pk)
          .exclude(asset_type__category=AssetType.Category.COMPUTER).exclude(attached_to=computer)
          .select_related("asset_type", "primary_user", "attached_to"))
    for word in words:
        qs = qs.filter(Q(hostname__icontains=word) | Q(serial_number__icontains=word) | Q(asset_tag__icontains=word)
                       | Q(model__icontains=word) | Q(asset_type__name__icontains=word)
                       | Q(primary_user__display_name__icontains=word) | Q(primary_user__last_name__icontains=word))
    return qs


def computers_for(item, words=()):
    """Computers this accessory could attach to: its person's first."""
    qs = (Device.objects.filter(retired=False, asset_type__category=AssetType.Category.COMPUTER)
          .exclude(pk=item.pk).select_related("asset_type", "primary_user"))
    for word in words:
        qs = qs.filter(Q(hostname__icontains=word) | Q(serial_number__icontains=word) | Q(model__icontains=word)
                       | Q(primary_user__display_name__icontains=word) | Q(primary_user__last_name__icontains=word))
    return qs


def suggested_links():
    """Loose accessories whose person has computers, with those computers. One computer
    = a sure match; several = the tech picks."""
    people_computers = {}
    for pc in (Device.objects.filter(retired=False, asset_type__category=AssetType.Category.COMPUTER)
               .exclude(primary_user=None).select_related("asset_type").order_by("hostname")):
        people_computers.setdefault(pc.primary_user_id, []).append(pc)
    items = (Device.objects.filter(retired=False, attached_to=None, primary_user_id__in=people_computers,
                                   asset_type__category=AssetType.Category.ACCESSORY)
             .select_related("asset_type", "primary_user").order_by("primary_user__display_name", "hostname"))
    return [(item, people_computers[item.primary_user_id]) for item in items]


def _count(devices):
    return f"{len(devices)} asset{pluralize(len(devices))}"


COPIED = ["asset_type", "status", "manufacturer", "model", "site", "location",
          "purchase_date", "purchase_price", "purchase_order", "warranty_expires"]


def copy_of(device):
    """An unsaved asset like this one, for "Copy": same kind of thing, bought the same way.
    Not what makes it one particular thing (name, serial, tag, addresses), nor whose it is,
    what it's attached to, its description or its history."""
    custom = dict(device.custom or {})
    for cf in CustomField.objects.filter(kind=CustomField.Kind.CHOICE):
        if cf.key in custom and custom[cf.key] not in cf.options:
            del custom[cf.key]  # an option no longer offered: the copy's form couldn't save it
    return Device(custom=custom, **{f: getattr(device, f) for f in COPIED})


def next_name(name):
    """LCD-17-004 -> the first free one of LCD-17-005, -006...; a name not ending in a number
    gets nothing (the tech names it)."""
    match = re.match(r"^(.*?)(\d+)$", name or "")
    if not match:
        return ""
    stem, digits = match.groups()
    taken = {n.lower() for n in Device.objects.filter(hostname__istartswith=stem).values_list("hostname", flat=True)}
    n = int(digits)
    for _ in range(1000):
        n += 1
        candidate = f"{stem}{n:0{len(digits)}d}"
        if candidate.lower() not in taken:
            return candidate
    return ""


def add_note(device, text, by):
    text = (text or "").strip()
    if not text:
        raise BulkError("Write the note first.")
    if len(text) > DeviceNote.MAX_LENGTH:
        raise BulkError(f"Notes are up to {DeviceNote.MAX_LENGTH:,} characters.")
    return DeviceNote.objects.create(device=device, text=text, by=by)


@transaction.atomic
def bulk(devices, action, data, by=None):
    """One change to many assets (the Assets list's bar). `data` is the posted form.
    Returns what to tell the tech; raises BulkError when there's nothing sensible to do."""
    now = timezone.now()
    if action == "status":
        value = data.get("status", "")  # "none" clears it
        status = DeviceStatus.objects.filter(pk=value).first() if value.isdigit() else None
        if value != "none" and not status:
            raise BulkError("Pick a status." if not value else "That status no longer exists.")
        changed = [d for d in devices if d.status_id != (status.pk if status else None)]
        for d in changed:
            old, d.status = d.status, status
            Device.objects.filter(pk=d.pk).update(status=status, updated_at=now)
            record_status(d, old, by)
        return f"Status {status or 'cleared'} on {_count(changed)}."
    if action == "site":
        value = data.get("site", "")  # "none" clears it
        site = Site.objects.filter(pk=value).first() if value.isdigit() else None
        if value != "none" and not site:
            raise BulkError("Pick a location." if not value else "That location no longer exists.")
        changed = [d for d in devices if d.site_id != (site.pk if site else None)]
        for d in changed:
            old, d.site = d.site, site
            Device.objects.filter(pk=d.pk).update(site=site, updated_at=now)
            record_site(d, old, by)
        return f"Location {site or 'cleared'} on {_count(changed)}."
    if action == "assign":
        from tickets.views import find_user  # tickets imports inventory; keep this one lazy
        text = data.get("owner", "").strip()
        person = find_user(text) if text else None
        if text and person is None:
            raise BulkError(f"No one called {text}.")
        if not text and data.get("unassign") != "1":
            raise BulkError("Type who gets them.")
        # Computers first, so their accessories go along with them instead of being pulled off.
        target = person.pk if person else None
        already = sum(1 for d in devices if d.primary_user_id == target)  # before any moved along
        for d in sorted(devices, key=lambda d: not d.is_computer):
            d.refresh_from_db(fields=["primary_user", "attached_to"])
            if d.primary_user_id != target:
                assign(d, person, by)
        done = f"Gave {_count(devices)} to {person}" if person else f"Unassigned {_count(devices)}"
        return done + (f" ({already} already were)." if already else ".")
    if action == "note":
        text = (data.get("note") or "").strip()
        for d in devices:
            add_note(d, text, by)
        return f"Note added to {_count(devices)}."
    if action == "retire":
        note = data.get("retired_notes", "").strip()[:255]
        changed = [d for d in devices if not d.retired]
        for d in changed:
            d.retired, d.retired_at, d.retired_notes = True, date.today(), note or d.retired_notes
            Device.objects.filter(pk=d.pk).update(retired=True, retired_at=d.retired_at,
                                                  retired_notes=d.retired_notes, updated_at=now)
            record_retired(d, by)
        return f"Retired {_count(changed)}."
    if action == "restore":
        changed = [d for d in devices if d.retired]
        for d in changed:
            d.retired = False
            Device.objects.filter(pk=d.pk).update(retired=False, updated_at=now)
            record_retired(d, by)
        return f"Back in use: {_count(changed)}."
    raise BulkError("Pick something to do.")
