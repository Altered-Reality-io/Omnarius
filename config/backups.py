"""When the last backup ran. scripts/backup.sh writes the time into the media volume once a
backup has fully succeeded; the app only reads it. A backup that quietly stops (the timer
broke, the disk filled) then shows up as a warning to the admins, instead of being found
out on the day a restore is needed."""

from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

from django.conf import settings

STALE_AFTER = timedelta(days=3)


def marker():
    return Path(settings.MEDIA_ROOT) / ".last-backup"


def last_backup():
    """The time of the last good backup, or None if none was ever recorded here."""
    try:
        text = marker().read_text()[:40].strip()
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt_timezone.utc)
    except (OSError, ValueError):
        return None


def status(now=None):
    """{"last": time or None, "stale": True if backups ran before but not lately}. Never
    having run isn't "stale": the install may back up some other way (Settings says so)."""
    last = last_backup()
    now = now or datetime.now(dt_timezone.utc)
    return {"last": last, "stale": bool(last and now - last > STALE_AFTER)}
