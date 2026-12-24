from django.conf import settings
from django.db import models
from django.utils import timezone


class DeviceStatus(models.Model):
    """Where a device is in its life: Waiting for Prep, Deployed, Out for Repair...
    The list is managed in Admin. Separate from `retired`, which is the archive."""

    class Color(models.TextChoices):
        GRAY = "gray", "Gray"
        BLUE = "blue", "Blue"
        SKY = "sky", "Light blue"
        GREEN = "green", "Green"
        AMBER = "amber", "Amber"
        RED = "red", "Red"
        PURPLE = "purple", "Purple"

    name = models.CharField(max_length=64, unique=True)
    description = models.CharField(max_length=255, blank=True)
    color = models.CharField(max_length=8, choices=Color.choices, default=Color.GRAY)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]
        verbose_name_plural = "device statuses"

    def __str__(self):
        return self.name


class Site(models.Model):
    """Where assets live: the office (or each office), "Remote" for everything at people's
    homes (the person says where), a server room or warehouse if you want it separate.
    The list is managed in Admin. The exact spot ("2nd floor, accounting") is the asset's
    own free-text location."""

    name = models.CharField(max_length=64, unique=True)
    address = models.TextField(blank=True, help_text="For real sites only. Never people's homes.")
    notes = models.TextField(blank=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


class AssetType(models.Model):
    """Laptop, Monitor, Printer... The list is managed in Admin. Its category decides
    what an asset's page and form show: a monitor has no OS, CPU or IP address."""

    class Category(models.TextChoices):
        COMPUTER = "computer", "Computer"
        NETWORK = "network", "Network / printer"
        ACCESSORY = "accessory", "Accessory"

    class Icon(models.TextChoices):
        MONITOR = "monitor", "Monitor / desktop"
        LAPTOP = "laptop", "Laptop"
        SERVER = "server", "Server"
        PRINTER = "printer", "Printer"
        NETWORK = "network", "Network"
        HDD = "hdd", "Drive"
        BOX = "box", "Box"

    name = models.CharField(max_length=64, unique=True)
    category = models.CharField(max_length=16, choices=Category.choices, default=Category.ACCESSORY,
                                help_text="Computer: hardware, OS, software, health. Network / printer: IP and "
                                          "MAC address. Accessory: neither; can be attached to a computer.")
    icon = models.CharField(max_length=16, choices=Icon.choices, default=Icon.BOX)
    order = models.PositiveSmallIntegerField(default=0)
    replace_years = models.PositiveSmallIntegerField(
        "replace after (years)", null=True, blank=True,
        help_text="Typical life from purchase, for the Lifecycle report. Blank or 0: not tracked.")

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


class CustomField(models.Model):
    """A field of your own on assets: "Connects to office via", "Badge number", "Last
    maintenance". Shown on the types it's for (none ticked = every type). Values live in
    Device.custom, keyed by this field's id ("cf12"), so renaming a field keeps its data."""

    class Kind(models.TextChoices):
        TEXT = "text", "Text"
        NUMBER = "number", "Number"
        DATE = "date", "Date"
        CHOICE = "choice", "List"
        YESNO = "yesno", "Yes / No"

    name = models.CharField(max_length=64, unique=True)
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.TEXT)
    choices = models.TextField(blank=True, help_text="List fields: one choice per line.")
    help_text = models.CharField(max_length=255, blank=True)
    types = models.ManyToManyField(AssetType, blank=True, related_name="custom_fields",
                                   help_text="Leave empty for every type.")
    remind_days = models.PositiveSmallIntegerField(
        null=True, blank=True, verbose_name="remind days before",
        help_text="Date fields: open a reminder ticket this many days before the date (blank = never).")
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name

    @property
    def key(self):
        # Not the bare id: Django reads an all-digit JSON key ("3") as an array index.
        return f"cf{self.pk}"

    @property
    def options(self):
        return [line.strip() for line in self.choices.splitlines() if line.strip()]


class Device(models.Model):
    hostname = models.CharField(max_length=255, db_index=True)
    # Blank = unclassified. Agents fill it from the chassis (see agents.ingest), never over a tech's choice.
    asset_type = models.ForeignKey(AssetType, null=True, blank=True, on_delete=models.PROTECT,
                                   related_name="devices", verbose_name="type")
    is_virtual = models.BooleanField(default=False)
    manufacturer = models.CharField(max_length=255, blank=True)
    model = models.CharField(max_length=255, blank=True)
    serial_number = models.CharField(max_length=255, blank=True, db_index=True)
    asset_tag = models.CharField(max_length=255, blank=True)
    # SMBIOS UUID: the agent's best key for "same machine" across renames/reimages.
    smbios_uuid = models.CharField(max_length=64, blank=True, db_index=True)

    os_name = models.CharField(max_length=255, blank=True)
    os_version = models.CharField(max_length=64, blank=True)
    os_build = models.CharField(max_length=64, blank=True)
    os_architecture = models.CharField(max_length=32, blank=True)
    os_install_date = models.DateTimeField(null=True, blank=True)

    cpu = models.CharField(max_length=255, blank=True)
    cpu_count = models.PositiveSmallIntegerField(null=True, blank=True)
    memory_mb = models.PositiveIntegerField(null=True, blank=True)
    bios_version = models.CharField(max_length=255, blank=True)
    bios_date = models.DateField(null=True, blank=True)

    domain = models.CharField(max_length=255, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    mac_address = models.CharField(max_length=64, blank=True)
    current_user = models.CharField(max_length=255, blank=True, help_text="Last logged-on user as reported")
    primary_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="devices",
    )
    site = models.ForeignKey(Site, null=True, blank=True, on_delete=models.SET_NULL, related_name="devices",
                             verbose_name="location")
    location = models.CharField(max_length=255, blank=True, verbose_name="where exactly",
                                help_text="Floor, room, rack, shelf...")
    # A monitor, dock or adapter goes with a computer, and its person follows that computer's.
    attached_to = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="attached", limit_choices_to={"retired": False})
    notes = models.TextField(blank=True)
    # Values of CustomFields: {"cf<field id>": "text" | number | "YYYY-MM-DD" | true/false}.
    custom = models.JSONField(default=dict, blank=True)
    # Agent-reported extras with no column of their own: antivirus, hotfixes,
    # TPM / Secure Boot / BitLocker state, monitors, memory slots...
    facts = models.JSONField(default=dict, blank=True)

    purchase_date = models.DateField(null=True, blank=True)
    purchase_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    warranty_expires = models.DateField(null=True, blank=True)
    purchase_order = models.CharField(max_length=255, blank=True)

    last_boot_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True, help_text="Last agent check-in")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    status = models.ForeignKey(DeviceStatus, null=True, blank=True, on_delete=models.SET_NULL, related_name="devices")
    retired = models.BooleanField(default=False)
    retired_at = models.DateField(null=True, blank=True)
    retired_notes = models.CharField(max_length=255, blank=True)
    spiceworks_id = models.IntegerField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["hostname"]

    def __str__(self):
        return self.hostname

    @property
    def cpu_detail(self):
        """"8 cores · 16 threads", with "2 processors" first on a multi-socket machine.
        cpu_count is processors (sockets); cores and threads come from the agents' facts.
        Spiceworks reported processors only: then just that."""
        facts = self.facts if isinstance(self.facts, dict) else {}

        def count(value):
            return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None

        def say(n, word):
            return f"{n} {word}{'' if n == 1 else 's'}"

        cores, threads = count(facts.get("cpu_cores")), count(facts.get("cpu_threads"))
        parts = []
        if self.cpu_count and (self.cpu_count > 1 or not cores):
            parts.append(say(self.cpu_count, "processor"))
        if cores:
            parts.append(say(cores, "core"))
        if threads and threads != cores:
            parts.append(say(threads, "thread"))
        return " · ".join(parts)

    @property
    def category(self):
        """The type's category; an unclassified asset an agent reports for is a computer."""
        if self.asset_type_id:
            return self.asset_type.category
        return AssetType.Category.COMPUTER if self.last_seen_at or self.os_name else ""

    @property
    def is_computer(self):
        return self.category == AssetType.Category.COMPUTER

    @property
    def is_accessory(self):
        return self.category == AssetType.Category.ACCESSORY


class DeviceEvent(models.Model):
    """An asset's history: who had it, what it went with, when it changed type,
    status or retired. Written from day one; never edited."""

    class Kind(models.TextChoices):
        ADDED = "added", "Added"
        ASSIGNED = "assigned", "Assigned"
        UNASSIGNED = "unassigned", "Unassigned"
        ATTACHED = "attached", "Attached"
        DETACHED = "detached", "Detached"
        TYPE = "type", "Type changed"
        STATUS = "status", "Status changed"
        LOCATION = "location", "Location changed"
        RETIRED = "retired", "Retired"
        RESTORED = "restored", "Back in use"

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    person = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="device_events")
    # The computer it was attached to / detached from.
    other = models.ForeignKey(Device, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    detail = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-at", "-id"]

    def __str__(self):
        return f"{self.device} {self.get_kind_display()} {self.at:%Y-%m-%d}"


class DeviceNote(models.Model):
    """A dated line in an asset's log: "Replaced the keyboard", "Re-imaged, same user". For
    the standing description of an asset there's still Device.notes."""

    MAX_LENGTH = 5000

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="note_log")
    text = models.TextField()
    by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    at = models.DateTimeField(default=timezone.now, db_index=True)
    # The Spiceworks device note it came from (its Notes tab: one running log per device).
    spiceworks_id = models.IntegerField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["-at", "-id"]

    def __str__(self):
        return f"{self.device} note {self.at:%Y-%m-%d}"

    def can_delete(self, user):
        """Its author, or an admin."""
        return user.is_authenticated and (self.by_id == user.pk or user.role == user.Role.ADMIN)


class Disk(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="disks")
    name = models.CharField(max_length=64)  # "C:"
    volume_name = models.CharField(max_length=255, blank=True)
    file_system = models.CharField(max_length=32, blank=True)
    size_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    free_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    bitlocker = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ["name"]
        unique_together = [("device", "name")]

    def __str__(self):
        return f"{self.device} {self.name}"


class NetworkAdapter(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="adapters")
    name = models.CharField(max_length=255)
    mac_address = models.CharField(max_length=64, blank=True)
    ip_addresses = models.CharField(max_length=512, blank=True)
    gateway = models.CharField(max_length=255, blank=True)
    dns_servers = models.CharField(max_length=512, blank=True)
    dhcp_enabled = models.BooleanField(null=True)

    def __str__(self):
        return f"{self.device} {self.name}"


class Software(models.Model):
    name = models.CharField(max_length=255)
    vendor = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["name"]
        unique_together = [("name", "vendor")]
        verbose_name_plural = "software"

    def __str__(self):
        return self.name


class SoftwareInstall(models.Model):
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="software")
    software = models.ForeignKey(Software, on_delete=models.CASCADE, related_name="installs")
    version = models.CharField(max_length=128, blank=True)
    install_date = models.DateField(null=True, blank=True)
    install_location = models.CharField(max_length=512, blank=True)

    class Meta:
        unique_together = [("device", "software", "version")]

    def __str__(self):
        return f"{self.software} {self.version} on {self.device}"


def device_file_path(instance, filename):
    return f"device-files/{instance.device_id}/{filename}"


class DeviceFile(models.Model):
    """Files kept against an asset: invoices, warranty PDFs, and BitLocker
    recovery keys. Techs only; never exposed through the end-user portal."""

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="files")
    file = models.FileField(upload_to=device_file_path, max_length=500)
    filename = models.CharField(max_length=255)
    description = models.CharField(max_length=255, blank=True)
    content_type = models.CharField(max_length=255, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    spiceworks_id = models.IntegerField(null=True, blank=True, unique=True)

    def __str__(self):
        return self.filename


class DeviceFileAccess(models.Model):
    """Who opened which device file. Mostly here for the BitLocker keys."""

    file = models.ForeignKey(DeviceFile, on_delete=models.CASCADE, related_name="accesses")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    accessed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-accessed_at"]
        verbose_name_plural = "device file accesses"

    def __str__(self):
        return f"{self.user} opened {self.file} at {self.accessed_at:%Y-%m-%d %H:%M}"


class SoftwareLicense(models.Model):
    """A product key (or a subscription) for one or more software titles. The Licenses page
    (inventory.licenses) groups them by title and compares seats with installs."""

    software = models.ManyToManyField(Software, blank=True, related_name="licenses")
    name = models.CharField("label", max_length=200, blank=True,
                            help_text="Optional, to tell keys apart: \"Office 2016 volume\", \"Front desk PCs\"")
    key = models.TextField(blank=True)
    is_volume = models.BooleanField(default=False)
    seat_limit = models.PositiveIntegerField(null=True, blank=True, help_text="Blank = unlimited")
    devices = models.ManyToManyField(Device, blank=True, related_name="licenses",
                                     help_text="The PCs this key is activated on (Spiceworks recorded it per install)")
    expires_on = models.DateField(null=True, blank=True)
    retired = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    spiceworks_id = models.IntegerField(null=True, blank=True, unique=True)

    def __str__(self):
        names = ", ".join(s.name for s in self.software.all()[:2])
        return f"License {self.pk}: {names or 'unassigned'}"

    @property
    def masked_key(self):
        """The key with all but its last 5 letters and digits hidden."""
        shown, out = 0, []
        for ch in reversed(self.key):
            if ch.isalnum():
                shown += 1
                out.append(ch if shown <= 5 else "•")
            else:
                out.append(ch)
        return "".join(reversed(out))


class LicenseKeyAccess(models.Model):
    """Every time a license key was shown in full."""

    license = models.ForeignKey(SoftwareLicense, on_delete=models.CASCADE, related_name="accesses")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-at"]


class Vault(models.Model):
    """The one key pair that protects BitLocker recovery keys.

    Agents get only the public half and encrypt each recovery password on the
    PC (RSA-OAEP-SHA256), so plaintext never reaches the server. The private
    half is stored here encrypted (AES-256-GCM) with a key derived (scrypt)
    from a passphrase only the techs know; without it, a database dump or
    backup holds nothing readable. See inventory/vault.py.
    """

    key_id = models.CharField(max_length=32, unique=True)
    public_key = models.TextField()
    # AES-GCM associated data the private key was sealed with (inventory.vault). Never edit.
    aad = models.CharField(max_length=64, default="omnarius-vault", editable=False)
    encrypted_private_key = models.BinaryField()
    nonce = models.BinaryField()
    kdf_salt = models.BinaryField()
    kdf_n = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    passphrase_changed_at = models.DateTimeField(null=True, blank=True)
    # The same private key sealed a second time under a random recovery code,
    # shown once at creation, for when the passphrase is forgotten.
    recovery_encrypted_private_key = models.BinaryField(null=True)
    recovery_nonce = models.BinaryField(null=True)
    recovery_salt = models.BinaryField(null=True)
    recovery_kdf_n = models.PositiveIntegerField(null=True)
    recovery_created_at = models.DateTimeField(null=True, blank=True)

    @property
    def has_recovery_code(self):
        return self.recovery_encrypted_private_key is not None

    def __str__(self):
        return f"Vault {self.key_id}"


class VaultEvent(models.Model):
    class Kind(models.TextChoices):
        CREATED = "created", "Vault created"
        PASSPHRASE_CHANGED = "passphrase_changed", "Passphrase changed"
        RECOVERY_GENERATED = "recovery_generated", "New recovery code"
        RECOVERY_USED = "recovery_used", "Recovery code used to reset the passphrase"
        RECOVERY_FAILED = "recovery_failed", "Wrong recovery code"
        PASSPHRASE_FAILED = "passphrase_failed", "Wrong passphrase on a vault change"

    kind = models.CharField(max_length=32, choices=Kind.choices)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-at"]

    @property
    def failed(self):
        return self.kind in (self.Kind.RECOVERY_FAILED, self.Kind.PASSPHRASE_FAILED)


class RecoveryKey(models.Model):
    """One BitLocker recovery password (numerical password protector), kept
    encrypted. History is never deleted: an old backup image may need an old key."""

    # PROTECT: deleting a device (even from Django admin) must never take its keys with it.
    device = models.ForeignKey(Device, on_delete=models.PROTECT, related_name="recovery_keys")
    volume = models.CharField(max_length=16, blank=True)
    protector_id = models.CharField(max_length=64)
    ciphertext = models.TextField()
    vault_key_id = models.CharField(max_length=32)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField()
    current = models.BooleanField(default=True, help_text="Still reported by the PC")

    class Meta:
        ordering = ["-current", "volume", "-last_seen_at"]
        constraints = [models.UniqueConstraint(fields=["device", "protector_id"], name="unique_recovery_protector")]

    @property
    def key_id_short(self):
        """What the BitLocker recovery screen shows as 'Key ID'."""
        return self.protector_id.strip("{}")[:8].upper()

    def __str__(self):
        return f"{self.device} {self.volume} {self.key_id_short}"


class RecoveryKeyAccess(models.Model):
    recovery_key = models.ForeignKey(RecoveryKey, on_delete=models.PROTECT, related_name="accesses")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    reason = models.CharField(max_length=255)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    success = models.BooleanField(default=True)
    # A failure that wasn't a wrong passphrase (the stored key couldn't be decrypted), so it
    # doesn't count toward the lockout. Never decided from `reason`: the tech types that.
    unreadable = models.BooleanField(default=False)
    # Refused at the daily limit (inventory/vault.py): logged, but not a wrong passphrase.
    refused = models.BooleanField(default=False)

    class Meta:
        verbose_name_plural = "recovery key accesses"
        ordering = ["-at"]


class Reminder(models.Model):
    """A date that came due on an asset (its warranty, or a date field with a reminder) and the
    ticket opened for it. One per asset, field and date, so a reminder is never repeated and a
    date that's moved (a renewed warranty) gets its own."""

    WARRANTY = "warranty"

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="reminders")
    what = models.CharField(max_length=16, help_text='"warranty", or a custom field\'s key ("cf3")')
    due = models.DateField()
    ticket = models.ForeignKey("tickets.Ticket", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["device", "what", "due"], name="one_reminder_per_date")]

    def __str__(self):
        return f"{self.device} {self.what} {self.due}"


class ImportDraft(models.Model):
    """An asset import between its preview and the Import button (inventory.csvio): the
    file's CSV text stays here, not in the page, so a big file isn't posted back. One per
    person; dropped on import, on the next upload, or after a day."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
