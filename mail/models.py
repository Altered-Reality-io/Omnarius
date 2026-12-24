from django.conf import settings
from django.db import models

from siteconfig import conf


class MailRule(models.Model):
    """One triage rule for the support mailbox. Rules run in `order`; the first match wins.
    A message that matches nothing goes to the Triage list."""

    class Action(models.TextChoices):
        TICKET = "ticket", "Make a ticket"
        PHISH = "phish", "Phish report ticket"
        FILE = "file", "File it (no ticket)"
        TRIAGE = "triage", "Triage (a tech decides)"

    order = models.PositiveIntegerField(default=500, db_index=True)
    name = models.CharField(max_length=120)
    enabled = models.BooleanField(default=True)
    sender = models.CharField(max_length=255, blank=True, help_text="Text the From address contains, or re:<regex>")
    subject = models.CharField(max_length=255, blank=True, help_text="Text the subject contains, or re:<regex>")
    body = models.CharField(max_length=255, blank=True, help_text="Text the body contains, or re:<regex>")
    action = models.CharField(max_length=16, choices=Action.choices)
    folder = models.CharField(
        max_length=255, blank=True,
        help_text='Where live mode moves the message, e.g. "365 Alerts" or "Inbox/Reports". '
                  "Blank = Completed. Triage always stays in the Inbox.",
    )
    category = models.ForeignKey("tickets.Category", null=True, blank=True, on_delete=models.SET_NULL)
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "pk"]

    def __str__(self):
        return self.name


class MailMessage(models.Model):
    """Every message the poller has seen, and what it did (or, in shadow mode,
    what it would have done). The Triage list is the `pending` rows."""

    class Decision(models.TextChoices):
        TICKET = "ticket", "New ticket"
        PHISH = "phish", "Phish report"
        REPLY = "reply", "Reply on a ticket"
        FILE = "file", "Filed"
        TRIAGE = "triage", "Triage"
        OWN = "own", "Our own mail"
        SENT = "sent", "Our reply (Outlook)"

    class State(models.TextChoices):
        SHADOW = "shadow", "Shadow (nothing done)"
        DONE = "done", "Done"
        PENDING = "pending", "Waiting in Triage"
        IGNORED = "ignored", "Ignored"
        ERROR = "error", "Error"

    internet_message_id = models.CharField(max_length=512, unique=True)
    graph_id = models.CharField(max_length=512)
    conversation_id = models.CharField(max_length=512, blank=True, db_index=True)
    received_at = models.DateTimeField(db_index=True)
    from_address = models.CharField(max_length=320, db_index=True)
    from_name = models.CharField(max_length=255, blank=True)
    subject = models.CharField(max_length=998, blank=True)
    preview = models.TextField(blank=True)
    auto_submitted = models.BooleanField(default=False)

    decision = models.CharField(max_length=16, choices=Decision.choices)
    state = models.CharField(max_length=16, choices=State.choices, db_index=True)
    rule = models.ForeignKey(MailRule, null=True, blank=True, on_delete=models.SET_NULL, related_name="messages")
    folder = models.CharField(max_length=255, blank=True)
    ticket = models.ForeignKey(
        "tickets.Ticket", null=True, blank=True, on_delete=models.SET_NULL, related_name="mail_messages",
    )
    phish_reporter = models.CharField(max_length=320, blank=True)
    phish_subject = models.CharField(max_length=998, blank=True)
    detail = models.TextField(blank=True)
    filed_at = models.DateTimeField(null=True, blank=True, help_text="When the email left the Inbox")
    attempts = models.PositiveSmallIntegerField(default=0)
    retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    processed_at = models.DateTimeField(auto_now_add=True)
    handled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    private = models.BooleanField(
        default=False, help_text="Added from Triage as an internal note: never the email a reply quotes")

    class Meta:
        ordering = ["-received_at"]

    def __str__(self):
        return f"{self.from_address}: {self.subject}"

    @property
    def waits_for_close(self):
        return (self.decision in (self.Decision.TICKET, self.Decision.PHISH, self.Decision.REPLY)
                and conf.MAIL_TICKET_MAIL == "on_close" and self.filed_at is None)


class MailState(models.Model):
    """Single row: the Graph delta cursors (Inbox, Sent Items) and when polling
    started (older mail is left alone, it's the techs' existing queue)."""

    delta_link = models.TextField(blank=True)
    sent_delta_link = models.TextField(blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    last_poll_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    # Which mailbox the cursors belong to (backend:address[@imap host]); see processor.poll.
    mailbox = models.CharField(max_length=400, blank=True)

    @classmethod
    def get(cls):
        return cls.objects.get_or_create(pk=1)[0]
