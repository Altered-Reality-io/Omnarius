"""Ticket mutations live here so the web UI, email-in and the Teams bot all
record the same history lines and timestamps."""

import os
import re

from django.core.exceptions import SuspiciousFileOperation
from django.db import transaction
from django.utils import timezone
from django.utils.text import get_valid_filename

from .models import Attachment, Comment, DeletedFile, Ticket

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # per file, same as device files

TRACKED_FIELDS = {
    "status": "status",
    "priority": "priority",
    "assignee": "assignee",
    "category": "category",
}


def _display(ticket, field):
    if field == "status":
        return ticket.get_status_display()
    if field == "priority":
        return ticket.get_priority_display()
    value = getattr(ticket, field)
    return str(value) if value else "nobody" if field == "assignee" else "none"


@transaction.atomic
def update_ticket(ticket, actor, **changes):
    """Apply field changes and write one event line per real change.
    Returns the event comments that were created.

    The ticket may have been loaded a while ago (mail processing, an open page). Lock the
    row and re-read these fields, compare against that, and write only what changed: a
    full save would undo whatever someone else changed meanwhile."""
    Ticket.objects.select_for_update().filter(pk=ticket.pk).first()
    ticket.refresh_from_db(fields=[*TRACKED_FIELDS, "closed_at"])
    events, fields = [], ["updated_at"]
    for field, value in changes.items():
        if field not in TRACKED_FIELDS:
            raise ValueError(f"untracked field {field}")
        before = _display(ticket, field)
        if getattr(ticket, field) == value:
            continue
        setattr(ticket, field, value)
        fields.append(field)
        after = _display(ticket, field)
        if field == "status":
            ticket.closed_at = timezone.now() if value == Ticket.Status.CLOSED else None
            fields.append("closed_at")
        if field == "assignee":
            body = f"Assigned to {after}" if value else f"Unassigned (was {before})"
        else:
            body = f"Changed {field} from {before} to {after}"
        events.append(Comment(ticket=ticket, author=actor, body=body, is_public=False, kind=Comment.Kind.EVENT))
    if events:
        ticket.save(update_fields=fields)
        Comment.objects.bulk_create(events)
    return events


@transaction.atomic
def rename_ticket(ticket, actor, summary):
    """Returns the history line, or None when nothing changed."""
    summary = " ".join(summary.split())[:255]
    Ticket.objects.select_for_update().filter(pk=ticket.pk).first()
    ticket.refresh_from_db(fields=["summary"])
    if not summary or summary == ticket.summary:
        return None
    before, ticket.summary = ticket.summary, summary
    ticket.save(update_fields=["summary", "updated_at"])
    return Comment.objects.create(ticket=ticket, author=actor, body=f"Renamed from \u201c{before}\u201d",
                                  is_public=False, kind=Comment.Kind.EVENT)


@transaction.atomic
def delete_comment(comment, actor):
    """For a duplicate or a mistake. Its attachments go with it (files queued for removal
    after the next backup), and a history line says whose comment was removed. Deleting
    a reply that was emailed doesn't unsend it."""
    ticket, author = comment.ticket, comment.author
    names = [a.file.name for a in comment.attachments.all() if a.file]
    comment.attachments.all().delete()
    what = "internal note" if comment.kind == Comment.Kind.NOTE or not comment.is_public else "reply"
    stamp = timezone.localtime(comment.created_at).strftime("%b %-d, %-I:%M %p")
    comment.delete()
    discard_files(names)
    return Comment.objects.create(ticket=ticket, author=actor, body=f"Deleted {author or 'unknown'}\u2019s {what} from {stamp}",
                                  is_public=False, kind=Comment.Kind.EVENT)


def link_device(ticket, actor, device):
    """Link or unlink happens once; the history line says who did it."""
    if ticket.devices.filter(pk=device.pk).exists():
        return None
    ticket.devices.add(device)
    return Comment.objects.create(ticket=ticket, author=actor, body=f"Linked device {device.hostname}",
                                  is_public=False, kind=Comment.Kind.EVENT)


def unlink_device(ticket, actor, device):
    if not ticket.devices.filter(pk=device.pk).exists():
        return None
    ticket.devices.remove(device)
    return Comment.objects.create(ticket=ticket, author=actor, body=f"Unlinked device {device.hostname}",
                                  is_public=False, kind=Comment.Kind.EVENT)


def safe_filename(name):
    """A name for storage. The real name is kept on the row; a sender or uploader controls
    it, so a name like ".." must not fail and a long one must not overflow the field."""
    try:
        stem, extension = os.path.splitext(get_valid_filename(name))
    except SuspiciousFileOperation:
        return "attachment"
    return f"{stem[:50]}{extension[:15]}"


def save_attachments(ticket, author, files, comment=None):
    """Store uploads on a ticket (on a note, or with no comment: shown under the description).
    Call inside the caller's transaction."""
    saved = []
    try:
        for upload in files:
            attachment = Attachment(ticket=ticket, comment=comment, filename=upload.name[:255],
                                    content_type=(upload.content_type or "")[:255], size=upload.size,
                                    uploaded_by=author)
            attachment.file.save(safe_filename(upload.name), upload, save=True)
            saved.append(attachment.file)
    except Exception:
        for stored in saved:  # the rows roll back with the transaction; the files wouldn't
            stored.delete(save=False)
        raise


@transaction.atomic
def add_reply(ticket, author, body, *, internal=False, close=False, files=()):
    """files: uploads a tech attached (internal notes only; the view refuses them on an
    email reply, since outbound mail doesn't carry attachments)."""
    if files and not internal:
        raise ValueError("attachments only go on internal notes")
    comment = Comment.objects.create(
        ticket=ticket, author=author, body=body.strip(),
        is_public=not internal,
        kind=Comment.Kind.NOTE if internal else Comment.Kind.COMMENT,
    )
    save_attachments(ticket, author, files, comment=comment)
    fields = ["updated_at"]
    if not internal and author.is_tech and ticket.first_response_at is None and author != ticket.requester:
        ticket.first_response_at = comment.created_at
        fields.append("first_response_at")
    ticket.save(update_fields=fields)
    events = update_ticket(ticket, author, status=Ticket.Status.CLOSED) if close else []
    return comment, events


@transaction.atomic
def create_ticket(*, summary, description, requester, created_by, source, files=(), **extra):
    ticket = Ticket.objects.create(
        summary=summary.strip(), description=description.strip(),
        requester=requester, created_by=created_by, source=source, **extra,
    )
    save_attachments(ticket, created_by, files)
    # No automatic device links: a guess here gives a device a false ticket history. The
    # ticket page suggests the requester's devices instead, and a tech links the right one.
    return ticket


QUARTER = re.compile(r"\b(\d{4})(\s*)(QTR|Q)(\s*)([1-4])\b", re.IGNORECASE)


@transaction.atomic
def delete_ticket(ticket):
    """Gone for good: comments, time and attachment rows cascade, and the files are
    queued for removal from disk (after the next backup). Sub-tickets are kept as
    standalone tickets; mail log rows keep their history but lose the link (the email
    itself is left where it is)."""
    names = [a.file.name for a in ticket.attachments.all() if a.file]
    ticket.delete()
    discard_files(names)


def discard_files(names):
    """Queue files whose rows were just deleted; part of the caller's transaction."""
    DeletedFile.objects.bulk_create([DeletedFile(name=n) for n in names if n])


def next_period(text):
    """'2026 QTR3 Vulnerability Scan' -> '2026 QTR4 ...'; QTR4 rolls into next year's QTR1.
    Text without a year+quarter comes back unchanged."""
    def bump(m):
        year, quarter = int(m.group(1)), int(m.group(5))
        year, quarter = (year + 1, 1) if quarter == 4 else (year, quarter + 1)
        return f"{year}{m.group(2)}{m.group(3)}{m.group(4)}{quarter}"
    return QUARTER.sub(bump, text)


def open_subtickets(ticket):
    return ticket.subtickets.filter(status__in=[Ticket.Status.OPEN, Ticket.Status.WAITING])


@transaction.atomic
def add_subticket(parent, created_by, *, summary, **fields):
    """A child ticket; whatever isn't given is inherited from the parent."""
    for name in ("requester", "assignee", "category", "priority"):
        fields.setdefault(name, getattr(parent, name))
    child = create_ticket(
        summary=summary, description=fields.pop("description", ""), created_by=created_by,
        source=Ticket.Source.WEB, parent=parent, **fields,
    )
    Comment.objects.create(ticket=parent, author=created_by, kind=Comment.Kind.EVENT, is_public=False,
                           body=f"Added sub-ticket #{child.pk}: {child.summary}")
    return child


@transaction.atomic
def close_subtickets(parent, actor):
    closed = []
    for child in open_subtickets(parent):
        update_ticket(child, actor, status=Ticket.Status.CLOSED)
        closed.append(child)
    if closed:
        Comment.objects.create(ticket=parent, author=actor, kind=Comment.Kind.EVENT, is_public=False,
                               body=f"Closed {len(closed)} open sub-ticket{'s' if len(closed) != 1 else ''}")
    return closed


@transaction.atomic
def clone_ticket(source, created_by, *, summary, include_subtickets=True, assignee=None):
    """Copy a ticket (and its sub-tickets) as new open tickets, e.g. next
    quarter's vulnerability scan. Sub-ticket titles and descriptions get the
    same quarter bump."""
    def copy(ticket, title, parent=None):
        new = create_ticket(
            summary=title, description=next_period(ticket.description), requester=ticket.requester, created_by=created_by,
            source=Ticket.Source.WEB, parent=parent, priority=ticket.priority, category=ticket.category,
            assignee=assignee or ticket.assignee,
        )
        new.devices.set(ticket.devices.all())
        return new

    clone = copy(source, summary)
    children = []
    if include_subtickets:
        children = [copy(c, next_period(c.summary), parent=clone) for c in source.subtickets.order_by("pk")]
    note = f"Cloned from #{source.pk}" + (f" with {len(children)} sub-tickets" if children else "")
    Comment.objects.create(ticket=clone, author=created_by, kind=Comment.Kind.EVENT, is_public=False, body=note)
    return clone
