# Local smoke tests only: same settings, throwaway SQLite instead of Postgres.
import os

from .settings import *  # noqa: F403

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("HELPDESK_SQLITE_PATH", BASE_DIR / "dev.sqlite3"),  # noqa: F405
    }
}
