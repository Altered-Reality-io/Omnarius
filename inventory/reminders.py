"""Dates coming due on assets: warranties ending, and date fields with a reminder set
("Battery replace by", "License renews"). The Coming due page lists them; the worker's
hourly run (config.jobs) opens one ticket for whatever newly came due, in the Unassigned
queue. Nothing is emailed: the ticket is the notice."""

from dataclasses import dataclass
from datetime import date, timedelta

from django.db import IntegrityError, transaction
from django.template.defaultfilters import date as format_date
from django.utils import timezone

from siteconfig import conf

from .models import CustomField, Device, Reminder


@dataclass
class Due:
    device: Device
    what: str  # Reminder.WARRANTY or a custom field key
    label: str  # "Warranty ends", "Battery replace by"
    due: date
    lead: int  # days ahead the reminder goes out

    @property
    def remind_on(self):
        return self.due - timedelta(days=self.lead)


def rules():
    """(what, label, lead days, custom field or None) for every date we remind about."""
    found = []
    if conf.WARRANTY_REMIND_DAYS > 0:
        found.append((Reminder.WARRANTY, "Warranty ends", conf.WARRANTY_REMIND_DAYS, None))
    for cf in CustomField.objects.filter(kind=CustomField.Kind.DATE, remind_days__isnull=False).prefetch_related("types"):
        found.append((cf.key, cf.name, cf.remind_days, cf))
    return found


def dates(start, end):
    """Every reminded date between start and end (inclusive) on assets in use, soonest first."""
    items = []
    active = Device.objects.filter(retired=False).select_related("asset_type", "primary_user")
    for what, label, lead, cf in rules():
        if cf is None:
            for d in active.filter(warranty_expires__range=(start, end)):
                items.append(Due(d, what, label, d.warranty_expires, lead))
            continue
        type_ids = {t.pk for t in cf.types.all()}
        # JSON dates are ISO strings, so the range compares as text.
        qs = active.filter(**{f"custom__{cf.key}__gte": start.isoformat(), f"custom__{cf.key}__lte": end.isoformat()})
        if type_ids:
            qs = qs.filter(asset_type__in=type_ids)
        for d in qs:
            try:
                items.append(Due(d, what, label, date.fromisoformat(d.custom[cf.key]), lead))
            except (TypeError, ValueError):
                continue
    return sorted(items, key=lambda i: (i.due, i.device.hostname.lower()))


def coming_due(today=None, back=30, ahead=90):
    """For the page: what passed in the last `back` days, and what's due in the next `ahead`
    (or within its reminder lead, if that's longer)."""
    today = today or timezone.localdate()
    longest = max([ahead] + [lead for _, _, lead, _ in rules()])
    items = dates(today - timedelta(days=back), today + timedelta(days=longest))
    reminded = {(r.device_id, r.what, r.due): r for r in Reminder.objects.filter(
        device__in=[i.device for i in items]).select_related("ticket")}
    past = [i for i in items if i.due < today]
    soon = [i for i in items if i.due >= today and (i.due <= today + timedelta(days=ahead) or i.remind_on <= today)]
    for i in past + soon:
        i.reminder = reminded.get((i.device.pk, i.what, i.due))
        i.days = (i.due - today).days
        i.ago = -i.days
    return past, soon


def describe(items):
    lines = []
    for i in items:
        d = i.device
        who = f", {d.primary_user}" if d.primary_user else ""
        lines.append(f"- {d.hostname} ({d.asset_type or 'Unclassified'}{who}): {i.label} {format_date(i.due, 'M j, Y')}")
    return "\n".join(lines)


def summary_for(items):
    if len(items) == 1:
        i = items[0]
        return f"{i.label} {format_date(i.due, 'M j')}: {i.device.hostname}"
    labels = sorted({i.label for i in items})
    hosts = {i.device.pk for i in items}
    return f"Coming due: {len(hosts)} asset{'s' if len(hosts) != 1 else ''} ({', '.join(labels).lower()})"


def run(today=None):
    """Open one ticket for every date whose reminder day has come and that hasn't had one.
    Safe to run as often as you like. Returns the ticket, or None."""
    from tickets.models import Ticket
    from tickets.services import create_ticket

    today = today or timezone.localdate()
    longest = max([0] + [lead for _, _, lead, _ in rules()])
    candidates = [i for i in dates(today, today + timedelta(days=longest)) if i.remind_on <= today]
    done = set(Reminder.objects.filter(device__in=[i.device for i in candidates]).values_list("device_id", "what", "due"))
    new = [i for i in candidates if (i.device.pk, i.what, i.due) not in done]
    if not new:
        return None
    try:
        with transaction.atomic():
            ticket = create_ticket(
                summary=summary_for(new)[:255],
                description="Coming due on these assets:\n\n" + describe(new)
                            + "\n\nRenew, replace or update the date on the asset, then close this ticket.",
                requester=None, created_by=None, source=Ticket.Source.REMINDER, priority=Ticket.Priority.LOW)
            ticket.devices.add(*{i.device for i in new})
            Reminder.objects.bulk_create([Reminder(device=i.device, what=i.what, due=i.due, ticket=ticket) for i in new])
    except IntegrityError:
        return None  # another run got there first
    return ticket
