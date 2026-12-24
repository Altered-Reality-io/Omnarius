import unittest

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory import assets, printing
from inventory.models import AssetType, Device


def kind(name):
    return AssetType.objects.get(name=name)


class PrintingTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.avery = User.objects.create_user("avery", display_name="Avery Quinn", email="avery@example.com")
        self.laptop = Device.objects.create(hostname="L-AVERY", serial_number="5CG111", asset_type=kind("Laptop"),
                                            primary_user=self.avery, memory_mb=16384, notes="Spare charger <in> desk")
        self.dock = Device.objects.create(hostname="DOCK-1", serial_number="PLG-9", asset_type=kind("Dock"))
        assets.attach(self.dock, self.laptop)
        self.client.force_login(self.tech)

    def test_spec_sheet(self):
        page = self.client.get(reverse("device_sheet", args=[self.laptop.pk]))
        self.assertContains(page, "L-AVERY")
        self.assertContains(page, "5CG111")
        self.assertContains(page, "Avery Quinn")
        self.assertContains(page, "16 GB")
        self.assertContains(page, "DOCK-1")  # what goes with it
        self.assertContains(page, "Spare charger &lt;in&gt; desk")
        self.assertContains(page, f"http://testserver/inventory/{self.laptop.pk}/")
        self.assertNotContains(page, "class=\"nav\"")  # no app chrome

    def test_labels_keep_the_order_and_options(self):
        url = reverse("device_labels")
        page = self.client.get(f"{url}?device={self.dock.pk}&device={self.laptop.pk}&device=999&device=x")
        self.assertEqual([l["device"] for l in page.context["labels"]], [self.dock, self.laptop])
        self.assertContains(page, "S/N PLG-9")
        self.assertContains(page, "size-sheet")
        page = self.client.get(f"{url}?device={self.dock.pk}&size=roll&skip=5")
        self.assertContains(page, "size-roll")
        self.assertEqual(page.context["skip_n"], 0)  # skipping is for sheets only
        page = self.client.get(f"{url}?device={self.dock.pk}&skip=500")
        self.assertEqual(page.context["skip_n"], 29)

    def test_bulk_labels(self):
        response = self.client.post(reverse("device_bulk"), {"pick": [self.laptop.pk, self.dock.pk], "action": "labels"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("device_labels") + "?device="))

    def test_end_users_cant(self):
        self.client.force_login(self.avery)
        self.assertEqual(self.client.get(reverse("device_sheet", args=[self.laptop.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("device_labels") + f"?device={self.laptop.pk}").status_code, 403)

    @unittest.skipIf(printing.segno is None, "segno not installed")
    def test_qr_code(self):
        svg = printing.qr_svg("https://omnarius.example/inventory/1/")
        self.assertTrue(svg.startswith("<svg"))
        self.assertContains(self.client.get(reverse("device_sheet", args=[self.laptop.pk])), "<svg")


class CpuDetailTests(TestCase):
    """cpu_count is processors (sockets), not cores (review: the spec sheet said cores)."""

    def detail(self, cpu_count, **facts):
        return Device(hostname="x", cpu_count=cpu_count, facts=facts).cpu_detail

    def test_labels(self):
        self.assertEqual(self.detail(1, cpu_cores=8, cpu_threads=16), "8 cores · 16 threads")
        self.assertEqual(self.detail(1, cpu_cores=4, cpu_threads=4), "4 cores")
        self.assertEqual(self.detail(2, cpu_cores=16, cpu_threads=32), "2 processors · 16 cores · 32 threads")
        self.assertEqual(self.detail(1), "1 processor")  # Spiceworks: processors only
        self.assertEqual(self.detail(None), "")
        self.assertEqual(self.detail(1, cpu_cores="8", cpu_threads=True), "1 processor")  # odd facts
