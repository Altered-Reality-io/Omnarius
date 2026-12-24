"""Agent reports are shaped and capped before they're stored, and odd facts can't break
the device page (review, Phase 1)."""
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from agents import ingest
from inventory.models import Device


class ShapeTests(TestCase):
    def setUp(self):
        self.device = Device.objects.create(hostname="PC-1")

    def test_wrong_kinds_are_dropped_not_a_500(self):
        ingest.apply_snapshot(self.device, {"computer": "nope", "facts": ["a"], "disks": "C:",
                                            "software": [1, "x", {"name": "Firefox"}], "adapters": None})
        self.device.refresh_from_db()
        self.assertEqual(list(self.device.software.values_list("software__name", flat=True)), ["Firefox"])
        self.assertEqual(ingest.merge_snapshot({"facts": "x"}, {"facts": {"a": 1}, "computer": 5}), {"facts": {"a": 1}})

    def test_a_malformed_section_wipes_nothing(self):
        ingest.apply_snapshot(self.device, {"software": [{"name": "Firefox"}], "disks": [{"name": "C:"}]})
        ingest.apply_snapshot(self.device, {"software": "garbage", "disks": {"C:": 1}})
        self.assertEqual(self.device.software.count(), 1)
        self.assertEqual(self.device.disks.count(), 1)
        ingest.apply_snapshot(self.device, {"software": []})  # a real empty list still clears
        self.assertEqual(self.device.software.count(), 0)

    def test_lists_are_capped(self):
        with self.assertLogs("agents.ingest", "WARNING"):
            ingest.apply_snapshot(self.device, {"disks": [{"name": f"D{n}"} for n in range(100)]})
        self.assertEqual(self.device.disks.count(), ingest.LIST_LIMITS["disks"])

    def test_numbers_out_of_range_are_dropped(self):
        ingest.apply_snapshot(self.device, {"computer": {"memory_mb": "1e999", "cpu_count": 2**40},
                                            "disks": [{"name": "C:", "size_bytes": 2**70}]})
        self.device.refresh_from_db()
        self.assertIsNone(self.device.cpu_count)
        self.assertIsNone(self.device.disks.get().size_bytes)

    def test_facts_are_capped(self):
        with self.assertLogs("agents.ingest", "WARNING"):
            ingest.apply_snapshot(self.device, {"facts": {"ok": 1, "huge": "x" * (ingest.FACT_MAX_BYTES + 1)}})
        self.device.refresh_from_db()
        self.assertEqual(self.device.facts, {"ok": 1})
        many = {f"k{n}": n for n in range(ingest.FACTS_MAX_KEYS + 50)}
        ingest.apply_snapshot(self.device, {"facts": many})
        self.device.refresh_from_db()
        self.assertLessEqual(len(self.device.facts), ingest.FACTS_MAX_KEYS)
        self.assertEqual(self.device.facts["ok"], 1)  # what was there stays


class OddFactsTests(TestCase):
    def test_device_page_survives_wrong_types(self):
        tech = User.objects.create_user("tech1", role=User.Role.TECH)
        device = Device.objects.create(hostname="PC-ODD", facts={
            "tpm": {"present": True, "version": 2.0, "manufacturer": 5},
            "firmware": 7, "secure_boot": True,
            "secure_boot_certs": {"kek": "abc", "db": [{"subject": 1, "not_after": 99}]},
            "antivirus": [{"name": 3, "enabled": True}], "defender": {"mode": 4},
            "pending_reboot": True, "pending_reboot_reasons": [1, None],
            "battery": {"health_percent": "80"},
            "drives": [{"model": 5, "wear_percent": "90", "temperature_c": "hot", "power_on_hours": "x",
                        "read_errors_uncorrected": "1", "available_spare_percent": "5",
                        "available_spare_threshold": 10, "temperature_max_c": "999"}],
            "update_history": "nope", "power_events": [{"at": 5}],
        })
        self.client.force_login(tech)
        with self.assertNoLogs("inventory.views", "ERROR"):  # every card coped, none left out
            response = self.client.get(reverse("device", args=[device.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "PC-ODD")

    def test_a_card_that_still_breaks_is_left_out(self):
        from unittest import mock
        tech = User.objects.create_user("tech1", role=User.Role.TECH)
        device = Device.objects.create(hostname="PC-2")
        self.client.force_login(tech)
        with mock.patch("inventory.views.drive_rows", side_effect=TypeError("boom")), \
                self.assertLogs("inventory.views", "ERROR"):
            self.assertEqual(self.client.get(reverse("device", args=[device.pk])).status_code, 200)
