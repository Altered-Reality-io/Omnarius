from django.contrib.auth.models import AbstractUser
from django.contrib.auth.models import UserManager as BaseUserManager
from django.conf import settings
from django.db import models


class UserManager(BaseUserManager):
    def create_superuser(self, username, email=None, password=None, **extra_fields):
        # Otherwise `manage.py createsuperuser` makes an end user, who can't see the tech UI.
        extra_fields.setdefault("role", User.Role.ADMIN)
        return super().create_superuser(username, email, password, **extra_fields)


class User(AbstractUser):
    """Techs and end users live in one table; `role` decides what they see.

    End users will mostly arrive via Entra SSO or a Teams message, so most
    of them never get a local password.
    """

    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        TECH = "tech", "Tech"
        END_USER = "end_user", "End user"

    role = models.CharField(max_length=16, choices=Role.choices, default=Role.END_USER)
    display_name = models.CharField(max_length=255, blank=True)
    title = models.CharField(max_length=255, blank=True)
    department = models.CharField(max_length=255, blank=True)
    location = models.CharField(max_length=255, blank=True)
    office_phone = models.CharField(max_length=64, blank=True)
    cell_phone = models.CharField(max_length=64, blank=True)
    email_signature = models.TextField(blank=True, help_text='Sign-off under emailed replies; blank = "Thanks," and first name')

    # Entra object ID, filled on first SSO login or Teams contact.
    entra_oid = models.CharField(max_length=64, blank=True, db_index=True)
    spiceworks_id = models.IntegerField(null=True, blank=True, unique=True)

    objects = UserManager()

    @property
    def signature(self):
        """What goes under this tech's emailed replies."""
        if self.email_signature.strip():
            return self.email_signature.strip()
        first = self.first_name or (self.display_name.split()[0] if self.display_name.strip() else self.username)
        return f"Thanks,\n{first}"

    @property
    def is_tech(self):
        return self.role in (self.Role.ADMIN, self.Role.TECH)

    @property
    def is_admin(self):
        """Admins also run the risky, hard-to-undo things: the BitLocker vault, deleting
        tickets and assets for good, letting agents in or cutting them off, mail rules."""
        return self.is_active and self.role == self.Role.ADMIN

    def __str__(self):
        return self.display_name or self.get_full_name() or self.email or self.username


class SpiceworksAlias(models.Model):
    """A Spiceworks user id that was merged into another account (e.g. an old
    account for the same person). The importer maps it straight to `user`."""

    spiceworks_id = models.IntegerField(unique=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="spiceworks_aliases")
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        verbose_name_plural = "Spiceworks aliases"

    def __str__(self):
        return f"Spiceworks #{self.spiceworks_id} -> {self.user}"


class LoginFailure(models.Model):
    """Recent failed sign-ins, counted per key ("pair:<ip>|<username>", "ip:<ip>",
    "user:<username>") so /login/ can slow down password guessing. See accounts/throttle.py."""

    key = models.CharField(max_length=400, unique=True)
    count = models.PositiveIntegerField(default=0)
    window_start = models.DateTimeField(db_index=True)


class TwoFactor(models.Model):
    """A person's authenticator app (accounts.twofactor). The secret is sealed with a key
    from SECRET_KEY, like the saved settings' secrets. Unconfirmed until the first good
    code, so a half-finished setup never asks for codes."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="two_factor")
    secret = models.JSONField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_step = models.BigIntegerField(default=0)  # the newest code used: none can be used twice
    created_at = models.DateTimeField(auto_now_add=True)


class RecoveryCode(models.Model):
    """One-time codes for a lost phone. Only a hash is kept."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recovery_codes")
    code_hash = models.CharField(max_length=64)
    used_at = models.DateTimeField(null=True, blank=True)
