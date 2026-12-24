"""Things the worker does on its own, about once an hour. Each job must be safe to run
again (it works out for itself what's already done), since a restart runs them at once."""

import logging

log = logging.getLogger(__name__)


def reminders():
    from inventory import reminders
    ticket = reminders.run()
    return f"reminder ticket #{ticket.pk}: {ticket.summary}" if ticket else ""


def recurring():
    from tickets import recurring
    opened = recurring.run()
    return ", ".join(f"#{t.pk} {t.summary}" for t in opened)


def import_drafts():
    """Asset import previews nobody finished (inventory.ImportDraft): gone after a day."""
    from datetime import timedelta
    from django.utils import timezone
    from inventory.models import ImportDraft
    gone, _ = ImportDraft.objects.filter(created_at__lt=timezone.now() - timedelta(days=1)).delete()
    return f"{gone} old import preview(s) removed" if gone else ""


JOBS = [reminders, recurring, import_drafts]


def run_all(stdout, stderr):
    for job in JOBS:
        try:
            if said := job():
                stdout.write(f"{job.__name__}: {said}")
        except Exception as exc:  # one broken job never stops the others or the mail
            stderr.write(f"{job.__name__} failed: {type(exc).__name__}: {exc}")
            log.exception("job %s failed", job.__name__)
