import tempfile
from datetime import datetime, timedelta, timezone

from django.test import TestCase, override_settings

from accounts.models import User
from config import backups


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class BackupStatusTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("boss", role=User.Role.ADMIN, is_staff=True))

    def write(self, when):
        backups.marker().write_text(when.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_never_ran_is_not_a_warning(self):
        backups.marker().unlink(missing_ok=True)
        self.assertEqual(backups.status(), {"last": None, "stale": False})
        page = self.client.get("/settings/site/")
        self.assertContains(page, "No backup has been recorded")
        self.assertNotContains(page, "systemctl status helpdesk-backup.timer")

    def test_recent_and_stale(self):
        self.write(datetime.now(timezone.utc) - timedelta(hours=5))
        self.assertFalse(backups.status()["stale"])
        self.assertContains(self.client.get("/settings/site/"), "Last backup:")
        self.write(datetime.now(timezone.utc) - timedelta(days=4))
        self.assertTrue(backups.status()["stale"])
        self.assertContains(self.client.get("/"), "systemctl status helpdesk-backup.timer")

    def test_techs_are_not_told(self):
        self.write(datetime.now(timezone.utc) - timedelta(days=9))
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))
        self.assertNotContains(self.client.get("/"), "helpdesk-backup.timer")

    def test_junk_in_the_file(self):
        backups.marker().write_text("not a date")
        self.assertIsNone(backups.last_backup())
