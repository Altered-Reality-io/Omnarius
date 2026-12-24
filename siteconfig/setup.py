"""First run: a new install with no admin yet.

The container runs `manage.py setup_code` before the web server starts. While nobody is
an admin, that prints a one-time code to the server log (`docker compose logs app`);
whoever can read the log can open /setup/, enter it, and make the first admin. Once an
admin exists the code is deleted and /setup/ is closed for good, so an install that
already has admins (an upgrade) never sees any of this.
"""

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.db import DatabaseError, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .models import SetupCode

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I to misread
GROUPS, GROUP_LEN = 7, 4  # 28 characters, 140 bits
LIFETIME = timedelta(hours=24)
MAX_TRIES = 10


def admin_exists():
    from accounts.models import User
    return User.objects.filter(role=User.Role.ADMIN, is_active=True).exists()


def is_open():
    """Is the wizard open: a code was made and there's still no admin?"""
    try:
        return SetupCode.objects.exists() and not admin_exists()
    except DatabaseError:  # before migrate
        return False


def _hash(code):
    normal = "".join(c for c in code.upper() if c.isalnum())
    return hashlib.sha256(normal.encode()).hexdigest()


def new_code():
    """Make a fresh code (any old one stops working) and return it, to print once."""
    code = "-".join("".join(secrets.choice(ALPHABET) for _ in range(GROUP_LEN)) for _ in range(GROUPS))
    with transaction.atomic():
        SetupCode.objects.all().delete()
        SetupCode.objects.create(code_hash=_hash(code), created_at=timezone.now())
    return code


WRONG = "That isn't the code from the server log."


@sensitive_variables("code")
def problem(row, code):
    """'' if `code` is right for this (locked) row, else why not."""
    if row is None:
        return "There's no setup code. Make one on the server: manage.py setup_code"
    if row.tries >= MAX_TRIES:
        return "Too many wrong codes. Make a new one on the server (restart the app, or manage.py setup_code)."
    if timezone.now() - row.created_at > LIFETIME:
        return "That code has expired. Make a new one on the server (restart the app, or manage.py setup_code)."
    if not hmac.compare_digest(row.code_hash, _hash(code or "")):
        return WRONG
    return ""


@sensitive_variables("code")
def check(code):
    """'' if the code is right, else why not. A wrong one counts towards MAX_TRIES; the
    row is locked so tries made at the same moment are all counted. The view checks
    again under the same lock when it saves (the code may have changed meanwhile)."""
    with transaction.atomic():
        row = SetupCode.objects.select_for_update().first()
        reason = problem(row, code)
        if reason == WRONG:
            row.tries += 1
            row.save(update_fields=["tries"])
    return reason
