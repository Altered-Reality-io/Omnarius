"""The Licenses page: product keys grouped by software title, seats against installs.

Installs are the active assets with the title in their software list, plus (for Windows)
those whose OS is that title: Spiceworks listed Windows as software, our agents report it
as the OS ("Microsoft Windows 11 Pro"). Two queries for the whole page."""

from dataclasses import dataclass, field
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from .models import Device, SoftwareInstall, SoftwareLicense


LIVE_DAYS = 30


def live_device_ids():
    """Assets whose software list is current: an approved agent reported in the last 30 days.
    Everyone else's list is whatever the last Spiceworks scan saw, however long ago."""
    from agents.models import Agent
    since = timezone.now() - timedelta(days=LIVE_DAYS)
    return set(Agent.objects.filter(status=Agent.Status.APPROVED, last_contact_at__gte=since)
               .exclude(device=None).values_list("device_id", flat=True))


def coverage():
    """How far the installed counts can be trusted: active computers by software list source."""
    from .models import AssetType
    computers = Device.objects.filter(retired=False, asset_type__category=AssetType.Category.COMPUTER)
    live = live_device_ids()
    with_list = set(computers.filter(software__isnull=False).values_list("pk", flat=True))
    every = set(computers.values_list("pk", flat=True))
    return {"live": len(every & live), "old": len(with_list - live), "none": len(every - with_list - live),
            "days": LIVE_DAYS}


def _mark(device, has_key, live):
    # The same Device object can be in several groups; copy so the marks are per group.
    from copy import copy
    device = copy(device)
    device.has_key, device.live = has_key, live
    return device


def _norm(name):
    name = (name or "").strip().lower()
    return name[len("microsoft "):] if name.startswith("microsoft windows") else name


@dataclass
class Group:
    title: str
    software_ids: set = field(default_factory=set)
    names: set = field(default_factory=set)
    licenses: list = field(default_factory=list)
    installed: list = field(default_factory=list)  # Device objects, .has_key set on each

    @property
    def seats(self):
        """Seats of the active keys; None = unlimited (a key with no limit)."""
        total = 0
        for lic in self.licenses:
            if lic.retired:
                continue
            if lic.seat_limit is None:
                return None
            total += lic.seat_limit
        return total

    @property
    def live_count(self):
        return sum(1 for d in self.installed if d.live)

    @property
    def without_key(self):
        return sum(1 for d in self.installed if not d.has_key)

    @property
    def over(self):
        """Installs with no key on record that the keys' unused seats can't cover."""
        if self.seats is None or not self.software_ids:
            return 0
        free = sum(max(0, lic.seat_limit - len(lic.devices.all())) for lic in self.licenses if not lic.retired)
        return max(0, self.without_key - free)


def _key_text(key):
    return "".join(ch for ch in key.upper() if ch.isalnum())


def review_reasons(lic, duplicates):
    """Why an active key might be wrong or out of date: imported data, typed by hand for 15 years."""
    reasons = []
    key = lic.key.strip()
    if not key:
        reasons.append("no key")
    elif len(key) > 60 or " " in key or not any(ch.isdigit() for ch in key):
        reasons.append("doesn't look like a key")
    elif _key_text(key) in duplicates:
        reasons.append("same key as another license")
    if not lic.software.all():
        reasons.append("no software title")
    pcs = lic.devices.all()
    if pcs and all(d.retired for d in pcs):
        reasons.append("only on retired PCs")
    if lic.expires_on and lic.expires_on < timezone.localdate():
        reasons.append("expired")
    return reasons


def groups(show="active", search=""):
    from collections import Counter
    counts = Counter(_key_text(k) for k in SoftwareLicense.objects.exclude(key="").values_list("key", flat=True))
    duplicates = {k for k, n in counts.items() if n > 1 and k}
    licenses = SoftwareLicense.objects.prefetch_related("software", "devices")
    if show in ("active", "review"):
        licenses = licenses.filter(retired=False)
    elif show == "retired":
        licenses = licenses.filter(retired=True)
    for word in search.split():
        licenses = licenses.filter(Q(name__icontains=word) | Q(software__name__icontains=word)
                                   | Q(software__vendor__icontains=word) | Q(notes__icontains=word)
                                   | Q(devices__hostname__icontains=word))
    # One group per title. A key for several titles (an upgrade key: Windows 10 or 11 Pro)
    # is listed, and its seats counted, under each: it covers either.
    by_title = {}
    for lic in licenses.distinct():
        lic.review = review_reasons(lic, duplicates) if not lic.retired else []
        if show == "review" and not lic.review:
            continue
        for software in lic.software.all() or [None]:
            title = software.name if software else "No software chosen"
            group = by_title.setdefault(title.lower(), Group(title))
            group.licenses.append(lic)
            if software:
                group.software_ids.add(software.pk)
                group.names.add(_norm(software.name))

    wanted = set().union(*(g.software_ids for g in by_title.values())) if by_title else set()
    by_software = {}
    for software_id, device_id in (SoftwareInstall.objects.filter(software_id__in=wanted, device__retired=False)
                                   .values_list("software_id", "device_id")):
        by_software.setdefault(software_id, set()).add(device_id)
    names = set().union(*(g.names for g in by_title.values())) if by_title else set()
    devices = {d.pk: d for d in Device.objects.filter(retired=False).select_related("primary_user")
               .only("pk", "hostname", "os_name", "primary_user")}
    live = live_device_ids()
    by_os = {}
    for d in devices.values():
        if _norm(d.os_name) in names:
            by_os.setdefault(_norm(d.os_name), set()).add(d.pk)

    for group in by_title.values():
        ids = set().union(*(by_software.get(s, set()) for s in group.software_ids), set())
        ids |= set().union(*(by_os.get(n, set()) for n in group.names), set())
        keyed = {d.pk for lic in group.licenses if not lic.retired for d in lic.devices.all()}
        group.installed = sorted((devices[i] for i in ids if i in devices), key=lambda d: d.hostname.lower())
        group.installed = [_mark(d, d.pk in keyed, d.pk in live) for d in group.installed]
        group.licenses.sort(key=lambda lic: (lic.retired, lic.name.lower(), lic.pk))
    return sorted(by_title.values(), key=lambda g: (g.title == "No software chosen", g.title.lower()))


REVEALS_PER_DAY = 30  # different license keys one person may see in full in 24 hours


def may_reveal(user, lic, ip=None):
    """Logs the reveal and says True; or False (and a ticket for the admins, once a day per
    person) when this would be one different key too many today. Seeing the same key
    again doesn't count. The person's row is locked, so reveals sent at once queue up."""
    from datetime import timedelta

    from django.db import transaction
    from django.utils import timezone

    from tickets.models import Ticket
    from tickets.services import create_ticket

    from accounts.models import User

    from .models import LicenseKeyAccess
    since = timezone.now() - timedelta(hours=24)
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()
        seen = set(LicenseKeyAccess.objects.filter(user=user, at__gte=since).values_list("license_id", flat=True))
        if lic.pk in seen or len(seen) < REVEALS_PER_DAY:
            LicenseKeyAccess.objects.create(license=lic, user=user, ip_address=ip)
            return True
        # Still under the lock, so refusals at once make one ticket.
        summary = f"License keys: limit reached ({user})"[:255]
        if Ticket.objects.filter(source=Ticket.Source.SECURITY, summary=summary, created_at__gte=since).exists():
            return False
        create_ticket(summary=summary, requester=None, created_by=None, source=Ticket.Source.SECURITY,
                      priority=Ticket.Priority.HIGH,
                      description=f"{user} has seen {len(seen)} different license keys in full in the last 24 "
                                  f"hours, and was just refused another ({lic}, from {ip or '?'}). If that "
                                  f"wasn't expected, disable the account and change its password.")
    return False
