"""Security review 2026-12-22: who may change shared things, file downloads, license keys."""

import tempfile

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from inventory import licenses
from inventory.models import Device, DeviceFile, LicenseKeyAccess, SoftwareLicense
from reports.models import SavedReport
from tickets.models import RecurringTicket, Ticket


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class SharedThingsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("boss", role=User.Role.ADMIN)
        self.maker = User.objects.create_user("maker", role=User.Role.TECH)
        self.other = User.objects.create_user("other", role=User.Role.TECH)
        self.device = Device.objects.create(hostname="PC-1")

    def test_device_file_delete(self):
        df = DeviceFile.objects.create(device=self.device, filename="a.txt", uploaded_by=self.maker,
                                       file=ContentFile(b"x", name="a.txt"), size=1)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse("device_file_delete", args=[df.pk])).status_code, 403)
        self.assertNotContains(self.client.get(reverse("device", args=[self.device.pk])), "device_file_delete")
        self.client.force_login(self.maker)
        self.assertEqual(self.client.post(reverse("device_file_delete", args=[df.pk])).status_code, 302)

    def test_device_file_is_always_a_download(self):
        df = DeviceFile.objects.create(device=self.device, filename="page.html", uploaded_by=self.maker,
                                       file=ContentFile(b"<script>alert(1)</script>", name="page.html"), size=25)
        self.client.force_login(self.other)
        response = self.client.get(reverse("device_file", args=[df.pk]))
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", response["Content-Security-Policy"])
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))

    def test_saved_report(self):
        report = SavedReport.objects.create(name="Mine", spec={}, created_by=self.maker)
        url = reverse("custom_report", args=[report.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {"action": "delete"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"action": "save", "name": "Hijacked"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"action": "save_as", "name": "My copy"}).status_code, 302)
        self.assertEqual(SavedReport.objects.get(pk=report.pk).name, "Mine")
        self.assertEqual(SavedReport.objects.get(name="My copy").created_by, self.other)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, {"action": "delete"}).status_code, 302)

    def test_recurring_ticket(self):
        from datetime import date
        schedule = RecurringTicket.objects.create(summary="Patch", starts_on=date(2026, 1, 1), next_on=date(2026, 1, 1),
                                                  created_by=self.maker, priority=Ticket.Priority.MEDIUM)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse("recurring_delete", args=[schedule.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("recurring_edit", args=[schedule.pk]), {"summary": "x"}).status_code, 403)
        self.assertContains(self.client.get(reverse("recurring_edit", args=[schedule.pk])), "can change this schedule")
        self.client.force_login(self.maker)
        self.assertEqual(self.client.post(reverse("recurring_delete", args=[schedule.pk])).status_code, 302)


class LicenseKeyRevealTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.client.force_login(self.tech)

    def test_daily_cap_and_alert(self):
        keys = [SoftwareLicense.objects.create(key=f"AAAAA-BBBBB-{i:05d}") for i in range(licenses.REVEALS_PER_DAY + 2)]
        for lic in keys[:licenses.REVEALS_PER_DAY]:
            self.assertContains(self.client.post(reverse("license_key", args=[lic.pk])), lic.key)
        refused = self.client.post(reverse("license_key", args=[keys[-1].pk]))
        self.assertNotContains(refused, keys[-1].key)
        self.assertContains(refused, "the most allowed")
        self.client.post(reverse("license_key", args=[keys[-2].pk]))
        self.assertEqual(Ticket.objects.filter(source=Ticket.Source.SECURITY).count(), 1)  # once a day
        self.assertContains(self.client.post(reverse("license_key", args=[keys[0].pk])), keys[0].key)  # seen already
        self.assertEqual(LicenseKeyAccess.objects.filter(user=self.tech).count(), licenses.REVEALS_PER_DAY + 1)

    def test_django_admin_hides_the_key(self):
        from django.contrib import admin
        self.assertIn("key", admin.site._registry[SoftwareLicense].exclude)
