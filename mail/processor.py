"""Decide what each support-mailbox message is and, in live mode, act on it.

Shadow mode records the decision and touches nothing: no tickets, no users,
no mailbox changes. Live mode creates the ticket/comment first, then moves the
message, so a failed move never loses a ticket.

Ticket mail (new tickets, phish reports, replies) stays in the Inbox while the
ticket is open, because the Inbox is the techs' queue; file_outstanding() moves it
to Completed once the ticket closes. HELPDESK_MAIL_TICKET_MAIL=immediately files it
straight away instead. A move that fails (Graph throttling, an outage) is tried
again by file_outstanding() at the next poll; only the move, never the ticket.

The support mailbox is for staff. Mail from outside the organization, or claiming to
be from inside but failing sender authentication, never opens or joins a ticket by
itself: it waits in Triage for a tech."""

import hashlib
import logging
import os
import re
from datetime import timedelta

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models import User
from agents.ingest import strip_nul
from siteconfig import conf
from tickets.models import Attachment, Comment, Ticket
from tickets.services import create_ticket, safe_filename, update_ticket

from . import parse
from .backend import MailError, identity
from .models import MailMessage, MailRule, MailState

log = logging.getLogger(__name__)
D = MailMessage.Decision
S = MailMessage.State
SMALL_INLINE = 20 * 1024  # inline images under this are signature logos
PHISH_DEDUPE = timedelta(days=2)
TICKET_KINDS = (D.TICKET, D.PHISH, D.REPLY)
# Failed rows that get retried (automatically, and from the log). A SENT row only fails
# after it was found to be live, so it needs no live check on retry.
RETRYABLE = (*TICKET_KINDS, D.SENT)
RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1))


def live(address=None):
    """Live mode, or shadow mode with this sender on the test list (HELPDESK_MAIL_LIVE_SENDERS)."""
    return conf.MAIL_MODE == "live" or (
        conf.MAIL_MODE == "shadow" and bool(address) and address.lower() in conf.MAIL_LIVE_SENDERS)


def poll(mailbox):
    """One pass over new Inbox mail. Returns the MailMessage rows it created."""
    state = MailState.get()
    if state.mailbox != identity():
        switch_mailbox(state)
    if state.started_at is None:
        state.started_at = timezone.now() - timedelta(hours=conf.MAIL_BACKFILL_HOURS)
        state.save(update_fields=["started_at"])  # a failed first pass must not move the cutoff forward
    ids, delta_link = mailbox.inbox_changes(state.delta_link, since=state.started_at)
    created = []
    for graph_id in new_since(ids, state.started_at):  # older mail is the techs' existing queue
        message = fetch(mailbox, graph_id)
        if message is None or MailMessage.objects.filter(internet_message_id=message_id(message)).exists():
            continue  # gone already, or a read/flag change on a message we already handled
        record = handle(message, mailbox, process)
        if record:
            created.append(record)
    sent_ids, sent_link = mailbox.folder_changes("sentitems", state.sent_delta_link, since=state.started_at)
    for graph_id in new_since(sent_ids, state.started_at):
        if MailMessage.objects.filter(graph_id=graph_id).exists():
            continue  # sent by the helpdesk itself (immutable IDs survive the move to Sent Items)
        message = fetch(mailbox, graph_id)
        if message is None or MailMessage.objects.filter(internet_message_id=message_id(message)).exists():
            continue
        record = handle(message, mailbox, process_sent)
        if record:
            created.append(record)
    state.sent_delta_link = sent_link
    if live() or conf.MAIL_LIVE_SENDERS:
        retry_failed(mailbox)
        file_outstanding(mailbox)  # only rows that were really handled (state done) are ever moved
    state.delta_link, state.last_poll_at, state.last_error = delta_link, timezone.now(), ""
    state.save()
    return created


def switch_mailbox(state):
    """The settings point at a different mailbox: start over there. The old cursors, and
    the IDs of mail not finished with (waiting in Triage, failed, not filed yet), mean
    nothing in the new one; an IMAP UID there could even be another message. So that mail
    is set aside, with a note, and nothing (poller, Retry, Triage buttons) acts on it."""
    old, state.mailbox = state.mailbox, identity()
    if not old:  # an install from before this was kept: same mailbox, carry on
        state.save(update_fields=["mailbox"])
        return
    log.warning("mailbox changed from %s to %s: starting over in the new one", old, state.mailbox)
    note = f"Set aside: the helpdesk moved to another mailbox ({state.mailbox.partition(':')[2]}). " \
           f"This email is still in the old one."[:2000]
    with transaction.atomic():
        MailMessage.objects.filter(state=S.DONE, filed_at__isnull=True).exclude(folder="").update(
            filed_at=timezone.now(), detail=note)
        MailMessage.objects.filter(state__in=(S.PENDING, S.ERROR)).update(
            state=S.IGNORED, retry_at=None, detail=note)
        state.delta_link = state.sent_delta_link = ""
        state.started_at = None  # set again just below, from MAIL_BACKFILL_HOURS
        state.last_error = ""
        state.save()


def new_since(changes, since):
    """IDs of changed messages received after `since`, checked before fetching
    anything (the first Sent Items sync lists every message ever sent)."""
    def is_new(received):
        try:
            return not received or parse_datetime(received) >= since
        except (ValueError, TypeError):
            return True  # can't tell; better to look at it than to lose it

    return [graph_id for graph_id, received in changes if is_new(received)]


def fetch(mailbox, graph_id):
    """A message from the mailbox, or None if there's nothing to do with it. Gone since it
    was listed: skip it. Outages and throttling stop the pass, and the cursor stays put so
    nothing is missed. Graph refusing this one message: record it, so it can't block the rest."""
    try:
        return mailbox.message(graph_id)
    except MailError as exc:
        if exc.status in (404, 410):
            return None
        if exc.status is None or exc.status >= 500 or exc.status in (401, 403, 408, 429):
            raise
        log.error("mail %s can't be read: %s", graph_id, exc)
        MailMessage.objects.get_or_create(internet_message_id=f"graph:{graph_id}"[:512], defaults={
            "graph_id": graph_id[:512], "received_at": timezone.now(), "decision": D.TRIAGE, "state": S.ERROR,
            "detail": f"Could not be read from the mailbox: {exc}"[:2000],
        })
        return None


def message_id(message):
    value = (message.get("internetMessageId") or f"graph:{message['id']}").replace("\x00", "")
    # Hashed rather than cut, so two long IDs that start alike stay different messages.
    return value if len(value) <= 512 else "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def received_at(message):
    try:
        return parse_datetime(message.get("receivedDateTime") or "") or timezone.now()
    except ValueError:
        return timezone.now()


def handle(message, mailbox, processor_fn):
    """Process one message so that its database changes and its row commit together, and
    so that whatever is wrong with this message cannot stop the mail behind it."""
    try:
        with transaction.atomic():
            return processor_fn(message, mailbox)
    except Exception as exc:
        log.exception("could not process mail %s", message.get("id"))
        try:
            address, name = parse.sender(strip_nul(message))
            return MailMessage.objects.create(
                internet_message_id=message_id(message), graph_id=str(message["id"])[:512],
                received_at=received_at(message), from_address=address[:320], from_name=name[:255],
                subject=strip_nul(str(message.get("subject") or ""))[:998], decision=D.TRIAGE, state=S.ERROR,
                detail=f"Could not be processed: {type(exc).__name__}: {exc}".replace("\x00", "")[:2000],
            )
        except Exception:
            log.exception("could not record the failure for mail %s", message.get("id"))
            return None


def record_failure(record, exc):
    """Schedule another try, until the delays run out. A tech can still retry from the log."""
    record.state, record.detail = S.ERROR, f"{type(exc).__name__}: {exc}".replace("\x00", "")[:2000]
    record.attempts += 1
    delay = RETRY_DELAYS[record.attempts - 1] if record.attempts <= len(RETRY_DELAYS) else None
    record.retry_at = timezone.now() + delay if delay else None


def retry(record, mailbox):
    """Try a failed message again, under the same rules as new mail: the sender is checked
    again unless a tech chose this action, and the row is locked so it only runs once."""
    with transaction.atomic():
        record = MailMessage.objects.select_for_update().get(pk=record.pk)
        if record.state != S.ERROR:
            return record
        record.detail, record.retry_at = "", None
        try:
            message = strip_nul(mailbox.message(record.graph_id))
            if record.decision == D.SENT and record.ticket is None:
                record.state, record.detail = S.IGNORED, "The ticket was deleted."
            elif record.decision == D.SENT:
                to = recipients(message)
                with transaction.atomic():
                    add_sent_comment(record.ticket, message, mailbox, to)
                record.state, record.detail = S.DONE, f"To: {', '.join(to)}"[:2000]
            elif not (record.handled_by_id or allowed_to_act(record, message)):
                record.decision, record.state, record.folder = D.TRIAGE, S.PENDING, ""
                record.detail = f"{why_not_staff(message)} Held instead of retried."
            else:
                act(record, message, mailbox)
        except Exception as exc:
            record_failure(record, exc)
        record.save()
    return record


def allowed_to_act(record, message):
    if not parse.from_staff(message):
        return False
    return record.decision != D.PHISH or parse.is_internal(record.phish_reporter)


def retry_failed(mailbox):
    due = MailMessage.objects.filter(state=S.ERROR, retry_at__lte=timezone.now(), decision__in=RETRYABLE)
    for record in due.order_by("received_at", "pk"):
        if record.decision == D.SENT or live(record.from_address):
            retry(record, mailbox)


def process(message, mailbox):
    message = strip_nul(message)
    address, name = parse.sender(message)
    subject = message.get("subject") or ""
    body = parse.body_text(message)
    record = MailMessage(
        internet_message_id=message_id(message), graph_id=message["id"][:512],
        conversation_id=(message.get("conversationId") or "")[:512],
        received_at=received_at(message),
        from_address=address[:320], from_name=name[:255], subject=subject[:998],
        preview=(message.get("bodyPreview") or "")[:1000],
        auto_submitted=parse.is_auto_submitted(message),
    )
    staff = parse.from_staff(message)
    ticket = None if record.auto_submitted else find_ticket(message)
    if address == conf.MAIL_MAILBOX.lower() and parse.sender_trusted(message):
        record.decision = D.OWN
    elif ticket and staff:
        record.decision, record.ticket = D.REPLY, ticket
    else:
        rule = parse.first_match(MailRule.objects.filter(enabled=True), address, subject, body)
        record.rule = rule
        record.decision = rule.action if rule else D.TRIAGE
        if ticket:
            # Kept on the row so Triage can offer "Add to ticket", never as a reply.
            record.ticket, record.decision = ticket, D.TRIAGE
            record.detail = f"{why_not_staff(message)} Mentions ticket #{ticket.pk}; not added to it."
        elif record.decision in (D.TICKET, D.PHISH) and not staff:
            record.decision, record.detail = D.TRIAGE, f"{why_not_staff(message)} Rule wanted: {record.rule.name}."
    if record.decision == D.PHISH:
        report = parse.phish_report(message)
        reporter = report[0] if report else address
        if parse.is_internal(reporter):
            record.phish_reporter = reporter[:320]
            record.phish_subject = (report[3] if report else parse.PHISH_PREFIX.sub("", subject))[:998]
        else:
            record.decision, record.detail = D.TRIAGE, f"Phish report names an outside reporter: {reporter}."[:2000]
    record.folder = target_folder(record)

    if record.decision == D.OWN:
        record.state = S.DONE
    elif not live(address):
        record.state = S.SHADOW
    elif record.decision == D.TRIAGE:
        record.state = S.PENDING
    else:
        try:
            act(record, message, mailbox)
        except Exception as exc:  # one bad message must not stop the poll
            record_failure(record, exc)
    record.save()
    return record


def why_not_staff(message):
    address = parse.sender(message)[0]
    if parse.is_internal(address):
        return f"Claims to be from {address} but failed sender authentication."
    return f"Outside sender ({address})."


def recipients(message):
    return [r["emailAddress"]["address"].lower() for key in ("toRecipients", "ccRecipients")
            for r in message.get(key) or [] if (r.get("emailAddress") or {}).get("address")]


def process_sent(message, mailbox):
    """A reply a tech sent from the support mailbox in Outlook. If it belongs to a ticket (same
    conversation or a [#n] tag) it becomes a public comment; any other outgoing mail
    is not recorded at all. It stays in Sent Items and never reopens a ticket."""
    message = strip_nul(message)
    if parse.sender(message)[0] != conf.MAIL_MAILBOX.lower():
        return None  # dragged in from elsewhere, not something the mailbox sent
    if parse.headers(message).get("x-omnarius-origin"):
        return None  # the helpdesk sent it, and recorded it then
    ticket = find_ticket(message)
    if ticket is None:
        return None
    to = recipients(message)
    record = MailMessage(
        internet_message_id=message_id(message), graph_id=message["id"][:512],
        conversation_id=(message.get("conversationId") or "")[:512],
        received_at=received_at(message),
        from_address=parse.sender(message)[0][:320], subject=(message.get("subject") or "")[:998],
        preview=(message.get("bodyPreview") or "")[:1000], decision=D.SENT, ticket=ticket,
        detail=f"To: {', '.join(to)}"[:2000],
    )
    if not (live() or any(live(address) for address in to)):
        record.state = S.SHADOW
    else:
        try:
            with transaction.atomic():
                add_sent_comment(ticket, message, mailbox, to)
            record.state = S.DONE
        except Exception as exc:  # e.g. Graph throttling while fetching attachments
            record_failure(record, exc)
    record.save()
    return record


def add_sent_comment(ticket, message, mailbox, to):
    body = parse.body_text(message, "uniqueBody") or parse.body_text(message)
    comment = Comment.objects.create(
        ticket=ticket, body=f"Sent from {conf.MAIL_MAILBOX} in Outlook to {', '.join(to)}\n\n{body}",
        is_public=True,
    )
    fields = ["updated_at"]
    if ticket.first_response_at is None:
        ticket.first_response_at = comment.created_at
        fields.append("first_response_at")
    ticket.save(update_fields=fields)
    save_attachments(ticket, comment, message, mailbox)
    return comment


def target_folder(record):
    if record.decision in (D.OWN, D.TRIAGE):
        return ""
    if record.rule and record.rule.folder:
        return record.rule.folder
    return conf.MAIL_DONE_FOLDER


def act(record, message, mailbox, actor=None):
    """Do what `record.decision` says. Used by the poller and the Triage buttons."""
    with transaction.atomic():
        if record.decision == D.REPLY:
            add_email_comment(record.ticket, message, mailbox)
        elif record.decision == D.TICKET:
            record.ticket = ticket_from_message(message, mailbox, record.rule, actor)
        elif record.decision == D.PHISH:
            record.ticket = phish_ticket(record, message, mailbox)
    record.state = S.DONE
    file_now(record, mailbox)


def file_now(record, mailbox):
    """Move the email out of the Inbox once the ticket or comment it made is committed. A
    move can't be rolled back: done inside the transaction, a later failure would undo the
    ticket and the row but leave the email filed, so it was never processed. A move that
    fails is noted on the row, and file_outstanding() tries again at the next poll."""
    if not record.folder or files_on_close(record):
        return
    graph_id, folder = record.graph_id, record.folder

    def move():
        try:
            mailbox.move(graph_id, folder)
        except Exception as exc:
            log.warning("could not file mail %s to %s: %s", graph_id, folder, exc)
            if record.pk:
                MailMessage.objects.filter(pk=record.pk).update(
                    detail=f"Not moved to {folder} yet (tried again at the next poll): {exc}"[:2000])
            return
        if record.pk:  # else file_outstanding() finds it filed already and marks it
            MailMessage.objects.filter(pk=record.pk, filed_at__isnull=True).update(filed_at=timezone.now())

    # Callers run inside a transaction (handle, retry, the Triage view), so the record is
    # saved by the time this runs; outside one it would run at once.
    transaction.on_commit(move)


def files_on_close(record):
    return record.decision in TICKET_KINDS and conf.MAIL_TICKET_MAIL == "on_close"


def file_outstanding(mailbox):
    """Move handled mail that should have left the Inbox and hasn't: filed mail whose move
    failed, and the email of closed tickets. Only the move is repeated; the ticket or
    comment was made when the row went to done. Mail someone already filed by hand is
    left where it is. A Graph error leaves the row for the next poll."""
    filed = []
    waiting = MailMessage.objects.filter(state=S.DONE, filed_at__isnull=True).exclude(folder="")
    if conf.MAIL_TICKET_MAIL == "on_close":
        waiting = waiting.filter(Q(decision=D.FILE) | Q(decision__in=TICKET_KINDS, ticket__status=Ticket.Status.CLOSED))
    else:
        waiting = waiting.filter(decision__in=(D.FILE, *TICKET_KINDS))
    for record in waiting.order_by("received_at", "pk"):
        try:
            outcome = mailbox.file_from_inbox(record.graph_id, record.folder)
        except Exception as exc:
            record.detail = f"Not moved to {record.folder} yet: {exc}"[:2000]
            record.save(update_fields=["detail"])
            continue
        record.filed_at = timezone.now()
        closed = record.decision in TICKET_KINDS and files_on_close(record)
        record.detail = "" if outcome == "moved" else f"{'Ticket closed; e' if closed else 'E'}mail was {outcome}."
        record.save(update_fields=["filed_at", "detail"])
        filed.append(record)
    return filed


def find_ticket(message):
    number = parse.ticket_number(message.get("subject"))
    ticket = Ticket.objects.filter(pk=number).first() if number else None
    # Only mail really on the ticket: a Triage row names a ticket without being part of it.
    on_tickets = MailMessage.objects.filter(ticket__isnull=False, decision__in=(*TICKET_KINDS, D.SENT))
    if ticket is None and message.get("conversationId"):
        earlier = (on_tickets.filter(conversation_id=message["conversationId"])
                   .select_related("ticket").order_by("-received_at").first())
        ticket = earlier.ticket if earlier else None
    # IMAP: the messages this one answers, nearest first, for clients that send only
    # In-Reply-To or cut References short. A hint like the rest: who may act is checked apart.
    for ref in (message.get("referenceIds") or [])[:20] if ticket is None else ():
        earlier = (on_tickets.filter(Q(internet_message_id=ref) | Q(conversation_id=ref))
                   .select_related("ticket").order_by("-received_at").first())
        if earlier:
            ticket = earlier.ticket
            break
    while ticket and ticket.merged_into_id:
        ticket = ticket.merged_into
    return ticket


def user_for(address, name):
    """The helpdesk user for a sender. Staff (our domain) get an account on first
    mail; outside senders never become a user, the ticket just notes who wrote."""
    if not parse.is_internal(address):
        return None
    user = User.objects.filter(email__iexact=address).first()
    if user:
        return user
    user = User(username=address[:150], email=address, display_name=name[:255], role=User.Role.END_USER)
    user.set_unusable_password()
    user.save()
    return user


def staff_user(message):
    """Only a sender who passed the staff check gets their name on anything."""
    return user_for(*parse.sender(message)) if parse.from_staff(message) else None


def from_line(message):
    address, name = parse.sender(message)
    return f"From: {name} <{address}>" if name else f"From: {address}"


def ticket_from_message(message, mailbox, rule=None, actor=None, *, requester=None, summary=None, extra_text=""):
    requester = requester or staff_user(message)
    body = parse.body_text(message)
    if requester is None:
        body = f"{from_line(message)}\n\n{body}"
    ticket = create_ticket(
        summary=(summary or parse.clean_subject(message.get("subject")))[:255],
        description=f"{extra_text}{body}", requester=requester, created_by=actor,
        source=Ticket.Source.EMAIL, category=rule.category if rule else None,
    )
    save_attachments(ticket, None, message, mailbox)
    return ticket


def phish_ticket(record, message, mailbox):
    earlier = MailMessage.objects.filter(
        decision=D.PHISH, phish_reporter=record.phish_reporter, phish_subject__iexact=record.phish_subject,
        received_at__gte=record.received_at - PHISH_DEDUPE, ticket__isnull=False,
    ).select_related("ticket").first()
    if earlier:
        record.detail = "Same report as an earlier message; no new ticket."
        return earlier.ticket
    report = parse.phish_report(message)
    reporter = user_for(record.phish_reporter, report[1] if report else "")
    disposition = f"Disposition: {report[2]}\n" if report and report[2] else ""
    return ticket_from_message(
        message, mailbox, record.rule, requester=reporter,
        summary=f"Phish report: {record.phish_subject or '(no subject)'}",
        extra_text=f"Reported by {record.phish_reporter}\n{disposition}\n",
    )


def add_email_comment(ticket, message, mailbox):
    author = staff_user(message)
    body = parse.body_text(message, "uniqueBody") or parse.body_text(message)
    if author is None:
        body = f"{from_line(message)}\n\n{body}"
    comment = Comment.objects.create(ticket=ticket, author=author, body=body, is_public=True)
    ticket.save(update_fields=["updated_at"])
    if ticket.status == Ticket.Status.CLOSED:
        update_ticket(ticket, None, status=Ticket.Status.OPEN)
    save_attachments(ticket, comment, message, mailbox)
    return comment


def save_attachments(ticket, comment, message, mailbox):
    if not message.get("hasAttachments"):
        return
    files, skipped = mailbox.attachments(message["id"])
    saved = []
    try:
        for name, content_type, data, inline in files:
            if inline and content_type.lower().startswith("image/") and len(data) < SMALL_INLINE:
                continue  # a signature logo
            name, content_type = parse.guess_untyped(name.replace("\x00", ""), content_type, data)
            attachment = Attachment.objects.create(
                ticket=ticket, comment=comment, file=ContentFile(data, name=safe_filename(name)),
                filename=name[:255], content_type=content_type.replace("\x00", "")[:255], size=len(data),
            )
            saved.append(attachment.file)
    except Exception:
        for stored in saved:  # the rows roll back with the message; the files wouldn't
            stored.delete(save=False)
        raise
    if skipped:
        Comment.objects.create(
            ticket=ticket, body="Email attachments not imported: " + ", ".join(skipped).replace("\x00", ""),
            is_public=False, kind=Comment.Kind.EVENT,
        )


def triage_add_to_ticket(record, mailbox, actor):
    """A tech decided this mail belongs on the ticket it mentions. It goes on as an
    internal note, because the sender isn't necessarily one of ours."""
    message = strip_nul(mailbox.message(record.graph_id))
    with transaction.atomic():
        comment = Comment.objects.create(
            ticket=record.ticket, is_public=False,
            body=f"Added from Triage by {actor}. {from_line(message)}\n\n"
                 f"{parse.body_text(message, 'uniqueBody') or parse.body_text(message)}",
        )
        save_attachments(record.ticket, comment, message, mailbox)
    record.decision, record.state, record.handled_by = D.REPLY, S.DONE, actor
    record.folder, record.detail, record.private = conf.MAIL_DONE_FOLDER, "", True
    file_now(record, mailbox)
    record.save()
    return record.ticket


def triage_make_ticket(record, mailbox, actor):
    message = strip_nul(mailbox.message(record.graph_id))
    record.decision, record.folder, record.handled_by = D.TICKET, conf.MAIL_DONE_FOLDER, actor
    act(record, message, mailbox, actor)
    record.save()
    return record.ticket


def triage_ignore(record, mailbox, actor, *, always=False):
    """Ignore = file to Completed. "Always" files this kind of mail from now on:
    a message that came in through a triage rule switches that rule to filing
    (a shared robot sender like Proofpoint also sends mail we want); anything
    else gets a new rule for its sender. In shadow mode only the rule changes."""
    if always and record.rule and record.rule.action == MailRule.Action.TRIAGE:
        record.rule.action = MailRule.Action.FILE
        record.rule.note = f"Switched to filing from Triage by {actor}."
        record.rule.save(update_fields=["action", "note"])
    elif always:
        record.rule = MailRule.objects.create(
            order=450, name=f"Ignore {record.from_address}", sender=f"re:^{re.escape(record.from_address)}$",
            action=MailRule.Action.FILE, folder=conf.MAIL_DONE_FOLDER, created_by=actor,
            note=f"Added from Triage: {record.subject[:200]}",
        )
    record.decision, record.handled_by, record.state = D.FILE, actor, S.IGNORED
    if live(record.from_address):
        record.folder = record.rule.folder if always and record.rule.folder else conf.MAIL_DONE_FOLDER
    record.save()
    if live(record.from_address):
        # Last, so everything before it is saved: if the move fails, the view's transaction
        # undoes it all and the tech sees the error; nothing can fail after it but the commit.
        mailbox.move(record.graph_id, record.folder)
