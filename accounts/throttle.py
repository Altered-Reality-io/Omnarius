"""Sign-in rate limiting, kept in the database so every gunicorn worker sees the same counts.

Failures are counted in a 15-minute window per (IP, username) pair and per IP. Over a
limit, sign-in from there is refused (even with the right password) until the window runs
out. The pair limit is the tight one: it stops guessing from one machine. Nothing locks an
account as such, so nobody can lock a real person out from other machines; instead, many
failures for one username across machines open a ticket for the admins.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from agents.services import client_ip

from .models import LoginFailure

log = logging.getLogger(__name__)

WINDOW = timedelta(minutes=15)
LIMITS = {"pair": 5, "ip": 20}  # refuse sign-in from there
ALERT_USER_FAILURES = 30  # failures for one username, from anywhere: tell the admins
MESSAGE = "Too many failed sign-ins. Wait 15 minutes and try again."


def keys(request, username):
    ip = client_ip(request) or "unknown"
    name = (username or "").strip().lower()[:150]
    return {"pair": f"pair:{ip}|{name}", "ip": f"ip:{ip}", "user": f"user:{name}"}


def blocked(request, username):
    since = timezone.now() - WINDOW
    rows = LoginFailure.objects.filter(key__in=keys(request, username).values(), window_start__gte=since)
    counts = {row.key: row.count for row in rows}
    return any(counts.get(key, 0) >= LIMITS[kind] for kind, key in keys(request, username).items() if kind in LIMITS)


def failed(request, username):
    now = timezone.now()
    with transaction.atomic():
        for kind, key in keys(request, username).items():
            row, _ = LoginFailure.objects.select_for_update().get_or_create(key=key, defaults={"window_start": now})
            if row.window_start < now - WINDOW:
                row.count, row.window_start = 0, now
            row.count += 1
            row.save(update_fields=["count", "window_start"])
            if kind in LIMITS and row.count == LIMITS[kind]:
                log.warning("sign-in locked for 15 min after %s failures: %s", row.count, key)
            if kind == "user" and row.count == ALERT_USER_FAILURES:
                alert_user(username, row.count)
        LoginFailure.objects.filter(window_start__lt=now - timedelta(days=1)).delete()  # old ones


def alert_user(username, count):
    """Many failures for one username from several machines: a ticket for the admins."""
    from tickets.models import Ticket
    from tickets.services import create_ticket
    log.warning("%s failed sign-ins for %r in 15 minutes", count, username)
    create_ticket(summary=f"Many failed sign-ins for {username!r}"[:255], source=Ticket.Source.SECURITY,
                  description=(f"{count} failed sign-ins for the username {username!r} in 15 minutes, from "
                               f"more than one machine (one machine alone is stopped after "
                               f"{LIMITS['pair']}). Someone may be guessing that password. The sign-in "
                               f"log is in the server log (docker compose logs app)."),
                  requester=None, created_by=None, priority=Ticket.Priority.HIGH)


CODE_LIMIT = 10  # wrong two-factor codes per person per window
CODE_MESSAGE = "Too many wrong codes. Wait 15 minutes and sign in again."


def code_blocked(user):
    row = LoginFailure.objects.filter(key=f"2fa:{user.pk}", window_start__gte=timezone.now() - WINDOW).first()
    return bool(row and row.count >= CODE_LIMIT)


def code_failed(request, user):
    """A wrong two-factor code. Whoever sent it had the password: at the limit, the admins
    get a ticket."""
    now = timezone.now()
    with transaction.atomic():
        row, _ = LoginFailure.objects.select_for_update().get_or_create(key=f"2fa:{user.pk}",
                                                                         defaults={"window_start": now})
        if row.window_start < now - WINDOW:
            row.count, row.window_start = 0, now
        row.count += 1
        row.save(update_fields=["count", "window_start"])
    if row.count == CODE_LIMIT:
        from tickets.models import Ticket
        from tickets.services import create_ticket
        log.warning("%s wrong two-factor codes for %s", row.count, user)
        create_ticket(summary=f"Wrong two-factor codes for {user}"[:255], source=Ticket.Source.SECURITY,
                      description=(f"{row.count} wrong two-factor codes for {user} ({user.get_username()}) in 15 "
                                   f"minutes, the last from {client_ip(request) or 'an unknown address'}. Whoever "
                                   f"sent them had the right password: if it wasn't {user}, change that password."),
                      requester=None, created_by=None, priority=Ticket.Priority.HIGH)


def code_succeeded(user):
    LoginFailure.objects.filter(key=f"2fa:{user.pk}").delete()


def succeeded(request, username):
    """The right password from here: forget this pair's failures (not the IP's or the name's)."""
    LoginFailure.objects.filter(key=keys(request, username)["pair"]).delete()


class ThrottledFormMixin:
    """For an AuthenticationForm: refuse while locked, count failures, clear on success."""

    throttled = False

    def clean(self):
        from django.core.exceptions import ValidationError
        # The username as Django signs in with it (Unicode-normalised), so another spelling
        # of the same name counts against the same limits.
        username = self.cleaned_data.get("username") or self.data.get("username", "")
        if blocked(self.request, username):
            self.throttled = True
            raise ValidationError(MESSAGE, code="throttled")
        try:
            cleaned = super().clean()
        except ValidationError:
            failed(self.request, username)
            raise
        succeeded(self.request, username)
        return cleaned
