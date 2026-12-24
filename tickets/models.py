from django.conf import settings
from django.db import models


class Category(models.Model):
    name = models.CharField(max_length=255, unique=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name


class Ticket(models.Model):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        WAITING = "waiting", "Waiting"
        CLOSED = "closed", "Closed"

    # Same numbering as Spiceworks so imported tickets keep their meaning.
    class Priority(models.IntegerChoices):
        HIGH = 1, "High"
        MEDIUM = 2, "Medium"
        LOW = 3, "Low"

    class Source(models.TextChoices):
        WEB = "web", "Web"
        PORTAL = "portal", "User portal"
        EMAIL = "email", "Email"
        TEAMS = "teams", "Teams"
        AGENT = "agent", "Agent alert"
        REMINDER = "reminder", "Reminder"
        SCHEDULE = "schedule", "Recurring"
        IMPORT = "import", "Spiceworks import"
        SECURITY = "security", "Security alert"

    summary = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN, db_index=True)
    priority = models.PositiveSmallIntegerField(choices=Priority.choices, default=Priority.MEDIUM)
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL)
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.WEB)

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="requested_tickets",
    )
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="assigned_tickets",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="created_tickets",
    )
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="subtickets",
    )
    merged_into = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="merged_tickets",
    )
    watchers = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="watched_tickets")
    devices = models.ManyToManyField("inventory.Device", blank=True, related_name="tickets")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    first_response_at = models.DateTimeField(null=True, blank=True)

    # Where the ticket came from outside the app, e.g. the email Message-ID
    # or the Teams conversation ID, so replies can be threaded back in.
    external_ref = models.CharField(max_length=512, blank=True, db_index=True)
    recurring = models.ForeignKey("RecurringTicket", null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="tickets", help_text="The schedule that opened it")
    spiceworks_id = models.IntegerField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "assignee"])]

    def __str__(self):
        return f"#{self.pk} {self.summary}"


class Comment(models.Model):
    class Kind(models.TextChoices):
        COMMENT = "comment", "Comment"
        NOTE = "note", "Internal note"
        EVENT = "event", "Event"  # status/assignee/subticket changes, written by the app

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    body = models.TextField(blank=True)
    is_public = models.BooleanField(default=True, help_text="Visible to the requester")
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.COMMENT)
    email_status = models.CharField(max_length=255, blank=True, help_text="Whether this reply was emailed, and to whom")
    created_at = models.DateTimeField(auto_now_add=True)
    spiceworks_id = models.IntegerField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"Comment on #{self.ticket_id} by {self.author}"


class TimeEntry(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="time_entries")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    seconds = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    spiceworks_id = models.IntegerField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["created_at"]
        verbose_name_plural = "time entries"

    def __str__(self):
        return f"{self.seconds // 60} min on #{self.ticket_id}"


def attachment_path(instance, filename):
    return f"attachments/{instance.ticket_id}/{filename}"


class Attachment(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="attachments")
    comment = models.ForeignKey(Comment, null=True, blank=True, on_delete=models.SET_NULL, related_name="attachments")
    file = models.FileField(upload_to=attachment_path, max_length=500)
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=255, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.filename


class DeletedFile(models.Model):
    """An uploaded file whose row was deleted. The file stays on disk until
    `manage.py cleanup_media`, which backup.sh runs after the night's backup: a backup's
    database dump then never names a file its media archive lacks."""

    name = models.CharField(max_length=500)
    deleted_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class RecurringTicket(models.Model):
    """A ticket opened on a schedule: "Check the UPS battery" every 3 months, on these UPSes.
    The worker's hourly run (config.jobs) opens it when it's due (tickets.recurring)."""

    class Unit(models.TextChoices):
        DAY = "day", "days"
        WEEK = "week", "weeks"
        MONTH = "month", "months"
        YEAR = "year", "years"

    summary = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL)
    priority = models.PositiveSmallIntegerField(choices=Ticket.Priority.choices, default=Ticket.Priority.MEDIUM)
    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    devices = models.ManyToManyField("inventory.Device", blank=True, related_name="recurring_tickets")
    every = models.PositiveSmallIntegerField(default=1)
    unit = models.CharField(max_length=8, choices=Unit.choices, default=Unit.MONTH)
    starts_on = models.DateField(help_text="The first time; later ones count from it, so the 31st stays the "
                                           "end of the month")
    next_on = models.DateField(db_index=True)
    per_asset = models.BooleanField("one ticket per asset", default=False)
    skip_if_open = models.BooleanField("skip while the last one is still open", default=True)
    enabled = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    last_run_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["next_on", "summary"]

    def __str__(self):
        return self.summary

    @property
    def schedule(self):
        unit = self.get_unit_display()
        return f"Every {unit[:-1]}" if self.every == 1 else f"Every {self.every} {unit}"
