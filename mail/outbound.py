"""Email a tech's public reply to the requester from the shared mailbox.

Nothing here ever goes outside the organization: not to a requester, a test sender
or anyone else. This checks the address, and Mailbox._send checks the draft itself.

The reply goes into the thread of the ticket's latest staff email (Graph createReply,
so Outlook threads it), with [#n] in the subject so the answer always finds the
ticket. In shadow mode only test senders (HELPDESK_MAIL_LIVE_SENDERS) are ever
emailed. The sent message is recorded so the Sent Items capture doesn't add the
same reply to the ticket a second time."""

from django.utils import timezone
from django.utils.html import linebreaks

from siteconfig import conf

from . import parse
from .backend import Mailbox, MailError, close_mailbox, configured
from .models import MailMessage
from .processor import TICKET_KINDS, live

D = MailMessage.Decision
S = MailMessage.State


def subject_for(ticket, subject=None):
    return f"RE: [#{ticket.pk}] {parse.clean_subject(subject or ticket.summary)}"


CLOSED_NOTE = ("This ticket is now closed. If you still need help, just reply to this email "
               "and it will reopen.")


def signed(comment, closed=False):
    """The reply as HTML (Graph treats the reply text as HTML, so plain newlines would
    run together): the tech's paragraphs, their own signature (My signature page), and a
    note when this reply also closed the ticket."""
    signature = linebreaks(comment.author.signature, autoescape=True) if comment.author else ""
    note = f'<p style="color:#555"><i>{CLOSED_NOTE}</i></p>' if closed else ""
    return (f'<div style="font-family:Calibri,Arial,sans-serif;font-size:11pt">'
            f'{linebreaks(comment.body.strip(), autoescape=True)}{signature}{note}</div>')


def email_comment(comment, mailbox=None, *, closed=False):
    """Send `comment` and store what happened in comment.email_status. Returns that
    status. Graph errors propagate so the view can tell the tech; the comment is saved
    either way."""
    if not comment.is_public or conf.MAIL_MODE not in ("shadow", "live") or not configured():
        return ""
    ticket = comment.ticket
    # Graph's reply quotes the email it replies to, so never reply to one a tech attached
    # privately from Triage.
    rows = (MailMessage.objects.filter(ticket=ticket, decision__in=TICKET_KINDS, state=S.DONE, private=False)
            .exclude(from_address="").order_by("-received_at"))
    source = next((row for row in rows if parse.is_internal(row.from_address)), None)
    # The requester, not whoever wrote last, so a new voice on a ticket can't redirect it.
    to = (ticket.requester.email if ticket.requester else "") or (
        (source.phish_reporter or source.from_address) if source else "")
    if not to:
        status = "Not emailed: no email address for the requester"
    elif not parse.is_internal(to):
        status = f"Not emailed: {to} is outside the organization"
    elif not live(to):
        status = f"Not emailed (shadow mode): would go to {to}"
    else:
        own = mailbox is None
        mailbox = mailbox or Mailbox()
        subject = subject_for(ticket, source.subject if source else None)
        try:
            sent = None
            if source:
                try:
                    sent = mailbox.send_reply(source.graph_id, to, signed(comment, closed), subject)
                except MailError as exc:
                    if exc.status not in (404, 409):
                        raise
                    # The email it would quote is gone (or can't be told apart from a copy):
                    # send it as a new message that still points back at the thread.
            if sent is None:
                sent = mailbox.send_new(to, signed(comment, closed), subject,
                                        in_reply_to=source.internet_message_id if source else None,
                                        conversation=source.conversation_id if source else None)
        finally:
            if own:
                close_mailbox(mailbox)
        MailMessage.objects.create(
            internet_message_id=sent.get("internetMessageId") or f"helpdesk-draft:{sent.get('id')}",
            graph_id=sent.get("id") or "", conversation_id=sent.get("conversationId") or "",
            received_at=timezone.now(), from_address=conf.MAIL_MAILBOX.lower(), subject=subject[:998],
            preview=comment.body[:1000], decision=D.SENT, state=S.DONE, ticket=ticket,
            detail=f"To: {to} (sent from the helpdesk)", handled_by=comment.author,
        )
        status = f"Emailed to {to}"
    comment.email_status = status[:255]
    comment.save(update_fields=["email_status"])
    return status
