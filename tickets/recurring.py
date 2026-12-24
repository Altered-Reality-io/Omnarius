"""Recurring tickets: open each schedule's ticket(s) when its day comes. Run by the worker
every hour (config.jobs); safe to run as often as you like, since a schedule moves to its
next date in the same transaction that opens its tickets."""

import calendar
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone

from .models import RecurringTicket, Ticket
from .services import create_ticket


def add_months(d, months):
    month = d.month - 1 + months
    year, month = d.year + month // 12, month % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def occurrence(schedule, n):
    """The nth date (0 = starts_on). Counted from the start, so a schedule on the 31st
    lands on the last day of short months and goes back to the 31st after."""
    step = schedule.every * n
    if schedule.unit == RecurringTicket.Unit.DAY:
        return schedule.starts_on + timedelta(days=step)
    if schedule.unit == RecurringTicket.Unit.WEEK:
        return schedule.starts_on + timedelta(weeks=step)
    if schedule.unit == RecurringTicket.Unit.MONTH:
        return add_months(schedule.starts_on, step)
    return add_months(schedule.starts_on, 12 * step)


def next_after(schedule, day):
    """The first date strictly after `day` (or starts_on itself, if that's later). Missed
    dates (the server was off for a week) aren't caught up: one ticket, then the next date."""
    start = schedule.starts_on
    if start > day:
        return start
    # Worked out, not counted up to: a daily schedule started long ago would take a loop
    # of hundreds of thousands of steps. n is the last step on or before `day` (months
    # can land a day or two early, at the end of a short month), so at most a couple of
    # steps on from there.
    if schedule.unit in (RecurringTicket.Unit.DAY, RecurringTicket.Unit.WEEK):
        days = schedule.every * (7 if schedule.unit == RecurringTicket.Unit.WEEK else 1)
        n = (day - start).days // days
    else:
        months = schedule.every * (12 if schedule.unit == RecurringTicket.Unit.YEAR else 1)
        n = max(0, ((day.year - start.year) * 12 + day.month - start.month) // months - 1)
    while (d := occurrence(schedule, n)) <= day:
        n += 1
    return d


def first_on_or_after(schedule, day):
    return schedule.starts_on if schedule.starts_on >= day else next_after(schedule, day - timedelta(days=1))


def still_open(schedule, device=None):
    tickets = schedule.tickets.exclude(status=Ticket.Status.CLOSED).filter(merged_into=None)
    return tickets.filter(devices=device).exists() if device else tickets.exists()


def open_tickets(schedule):
    """The ticket(s) for one run. Returns those opened (none if all were skipped)."""
    active = list(schedule.devices.filter(retired=False).order_by("hostname"))
    if schedule.devices.exists() and not active:
        return []  # everything it was for has been retired
    if schedule.per_asset and active:
        groups = [[d] for d in active]
    else:
        groups = [active]
    # Someone who has left (or is no longer a tech) gets nothing: it lands in Unassigned instead.
    who = schedule.assignee
    assignee = who if who and who.is_active and who.is_tech else None
    opened = []
    for group in groups:
        if schedule.skip_if_open and still_open(schedule, group[0] if schedule.per_asset and group else None):
            continue
        summary = f"{schedule.summary}: {group[0].hostname}" if schedule.per_asset and group else schedule.summary
        ticket = create_ticket(
            summary=summary[:255], description=schedule.description, requester=None, created_by=None,
            source=Ticket.Source.SCHEDULE, priority=schedule.priority, category=schedule.category,
            assignee=assignee, recurring=schedule)
        if group:
            ticket.devices.add(*group)
        opened.append(ticket)
    return opened


def run(today=None):
    """Every enabled schedule that's due. Returns the tickets opened."""
    today = today or timezone.localdate()
    opened = []
    for pk in RecurringTicket.objects.filter(enabled=True, next_on__lte=today).values_list("pk", flat=True):
        with transaction.atomic():
            schedule = (RecurringTicket.objects.select_for_update(skip_locked=True)
                        .filter(pk=pk, enabled=True, next_on__lte=today).first())
            if schedule is None:
                continue  # another run has it
            opened += open_tickets(schedule)
            schedule.next_on = next_after(schedule, today)
            schedule.last_run_at = timezone.now()
            schedule.save(update_fields=["next_on", "last_run_at"])
    return opened
