from django.conf import settings
from django.db import models

from inventory.models import Device


class Agent(models.Model):
    """One enrolled inventory agent: our own, or a Spiceworks agent still
    reporting through the /dataloader compatibility endpoints.

    Nothing an agent sends touches a Device until an admin approves it; until
    then its latest data is parked in `pending_snapshot`.
    """

    class Kind(models.TextChoices):
        NATIVE = "native", "Helpdesk agent"
        SPICEWORKS = "spiceworks", "Spiceworks agent"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        REVOKED = "revoked", "Revoked"
        # Spiceworks agents only: told to uninstall at every contact until it goes quiet.
        # RETIRED = silent for UNINSTALL_QUIET after the command went out; if it ever
        # calls again the uninstall didn't take, so it goes back to RETIRING.
        RETIRING = "retiring", "Uninstall requested"
        RETIRED = "retired", "Uninstalled"

    kind = models.CharField(max_length=16, choices=Kind.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    # What the agent calls itself: SMBIOS UUID for ours, the serial number
    # (its "uuid" form field) for Spiceworks agents.
    uid = models.CharField(max_length=128, db_index=True)
    hostname = models.CharField(max_length=255, blank=True)
    serial_number = models.CharField(max_length=255, blank=True)
    smbios_uuid = models.CharField(max_length=64, blank=True)
    manufacturer = models.CharField(max_length=255, blank=True)
    model = models.CharField(max_length=255, blank=True)
    agent_version = models.CharField(max_length=32, blank=True)

    device = models.ForeignKey(Device, null=True, blank=True, on_delete=models.SET_NULL, related_name="agents")
    # sha256 of the secret half of our agent's token; empty for Spiceworks agents.
    token_hash = models.CharField(max_length=64, blank=True)
    public_key = models.TextField(blank=True)

    last_ip = models.GenericIPAddressField(null=True, blank=True)
    # Old Spiceworks agents only: reported from a new public address (agents.legacy.note_address).
    address_changed_at = models.DateTimeField(null=True, blank=True)
    previous_ip = models.GenericIPAddressField(null=True, blank=True)
    enrolled_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    last_contact_at = models.DateTimeField(null=True, blank=True)
    last_report_at = models.DateTimeField(null=True, blank=True)
    scan_requested = models.BooleanField(default=False)
    uninstall_sent_at = models.DateTimeField(null=True, blank=True, help_text="First time a Spiceworks agent was told to uninstall")
    pending_snapshot = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["hostname"]

    def __str__(self):
        return f"{self.hostname or self.uid} ({self.get_kind_display()}, {self.get_status_display().lower()})"

    @property
    def is_active(self):
        return self.status in (self.Status.PENDING, self.Status.APPROVED)


class BlockedAgent(models.Model):
    """A PC whose enrollments are refused. A revoked or rejected agent that is still
    installed drops its token and enrolls again at once, so without this it lands back
    in the approval queue after every Revoke or Reject; refused, it backs off (15 min,
    doubling to 6 h) and goes quiet. Keyed on the SMBIOS UUID the agent sends, which a
    reimage doesn't change. That is self-reported under the shared enrollment key, so
    this filters noise; the token is still what keeps a PC out."""

    uid = models.CharField(max_length=128, unique=True)
    hostname = models.CharField(max_length=255, blank=True)
    serial_number = models.CharField(max_length=255, blank=True)
    blocked_at = models.DateTimeField(auto_now_add=True)
    blocked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    attempts = models.PositiveIntegerField(default=0, help_text="Enrollments refused since it was blocked")
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-blocked_at"]

    def __str__(self):
        return f"{self.hostname or self.uid} (blocked)"
