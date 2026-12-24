from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory.models import AssetType, Device, DeviceNote


class NoteTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan", display_name="Jordan", role=User.Role.TECH)
        self.riley = User.objects.create_user("riley", display_name="Riley", role=User.Role.TECH)
        self.boss = User.objects.create_user("boss", role=User.Role.ADMIN)
        self.pc = Device.objects.create(hostname="PC-1", asset_type=AssetType.objects.get(name="Desktop"),
                                        notes="Front desk kiosk")
        self.client.force_login(self.jordan)

    def add(self, text, pk=None):
        return self.client.post(reverse("device_note_add", args=[pk or self.pc.pk]), {"text": text}, follow=True)

    def test_add_and_show(self):
        page = self.add("Replaced keyboard <b>\nsee https://example.com/kb")
        note = DeviceNote.objects.get()
        self.assertEqual((note.device, note.by, note.text), (self.pc, self.jordan, "Replaced keyboard <b>\nsee https://example.com/kb"))
        self.assertContains(page, "Replaced keyboard &lt;b&gt;<br>")
        self.assertContains(page, 'href="https://example.com/kb"')
        self.assertContains(page, "Front desk kiosk")  # the standing description stays
        self.assertContains(self.add("   "), "Write the note first.")
        self.assertEqual(DeviceNote.objects.count(), 1)

    def test_only_author_or_admin_deletes(self):
        self.add("mine")
        note = DeviceNote.objects.get()
        self.client.force_login(self.riley)
        self.assertNotContains(self.client.get(reverse("device", args=[self.pc.pk])), reverse("device_note_delete", args=[note.pk]))
        self.assertContains(self.client.post(reverse("device_note_delete", args=[note.pk]), follow=True), "Only whoever wrote")
        self.client.force_login(self.boss)
        self.client.post(reverse("device_note_delete", args=[note.pk]))
        self.assertFalse(DeviceNote.objects.exists())

    def test_bulk_note(self):
        other = Device.objects.create(hostname="PC-2")
        page = self.client.post(reverse("device_bulk"), {"pick": [self.pc.pk, other.pk], "action": "note",
                                                         "note": "Firmware 1.2 applied"}, follow=True)
        self.assertContains(page, "Note added to 2 assets.")
        self.assertEqual(set(DeviceNote.objects.values_list("device__hostname", flat=True)), {"PC-1", "PC-2"})
        page = self.client.post(reverse("device_bulk"), {"pick": [self.pc.pk], "action": "note", "note": ""}, follow=True)
        self.assertContains(page, "Write the note first.")

    def test_bulk_is_all_or_nothing(self):
        from unittest import mock
        from inventory import assets
        other = Device.objects.create(hostname="PC-2")
        real = assets.add_note
        calls = []

        def flaky(device, text, by):
            calls.append(device)
            if len(calls) == 2:
                raise RuntimeError("disk full")
            return real(device, text, by)

        with mock.patch.object(assets, "add_note", flaky), self.assertRaises(RuntimeError):
            assets.bulk([self.pc, other], "note", {"note": "x"}, self.jordan)
        self.assertFalse(DeviceNote.objects.exists())

    def test_end_users_cant(self):
        avery = User.objects.create_user("avery", email="avery@example.com")
        self.client.force_login(avery)
        self.assertEqual(self.client.post(reverse("device_note_add", args=[self.pc.pk]), {"text": "x"}).status_code, 403)
