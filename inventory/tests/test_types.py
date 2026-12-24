from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from agents.ingest import apply_snapshot
from inventory.models import AssetType, Device
from inventory.types import computer_type, type_named


def kind(name):
    return AssetType.objects.get(name=name)


class AssetTypeTests(TestCase):
    def test_agent_types_an_unclassified_computer_from_its_chassis(self):
        device = Device.objects.create(hostname="L-NEW")
        apply_snapshot(device, {"computer": {"os_name": "Windows 11 Pro"}, "facts": {"chassis": "laptop"}})
        device.refresh_from_db()
        self.assertEqual(device.asset_type, kind("Laptop"))
        self.assertTrue(device.is_computer)

    def test_agent_never_overrides_a_techs_type(self):
        device = Device.objects.create(hostname="KIOSK", asset_type=kind("Server"))
        apply_snapshot(device, {"facts": {"chassis": "laptop"}})
        device.refresh_from_db()
        self.assertEqual(device.asset_type, kind("Server"))

    def test_agent_marks_virtual_machines(self):
        device = Device.objects.create(hostname="VM-NEW")
        apply_snapshot(device, {"facts": {"chassis": "unknown", "virtual": True}})
        device.refresh_from_db()
        self.assertEqual((device.is_virtual, device.asset_type), (True, kind("Server")))
        apply_snapshot(device, {"facts": {"virtual": "yes"}})  # only a real true/false counts
        device.refresh_from_db()
        self.assertTrue(device.is_virtual)

    def test_computer_type_fallbacks(self):
        self.assertEqual(computer_type("unknown", virtual=True), kind("Server"))
        self.assertEqual(computer_type(None), kind("Desktop"))
        self.assertEqual(computer_type("TABLET"), kind("Tablet"))

    def test_imported_names_fold_into_ours(self):
        self.assertEqual(type_named("LCD"), kind("Monitor"))
        self.assertEqual(type_named("Scanner  USB"), kind("Scanner"))
        self.assertEqual(type_named("NetworkPrinter"), kind("Printer"))
        self.assertIsNone(type_named(""))
        self.assertIsNone(type_named("Unknown"))
        made = type_named("Label Maker")
        self.assertEqual((made.name, made.category), ("Label Maker", AssetType.Category.ACCESSORY))
        self.assertEqual(type_named("label maker"), made)

    def test_category_drives_what_a_device_is(self):
        monitor = Device(hostname="M1", asset_type=kind("Monitor"))
        self.assertTrue(monitor.is_accessory)
        self.assertFalse(monitor.is_computer)
        self.assertTrue(Device(hostname="X", os_name="Ubuntu").is_computer)  # unclassified, but reports an OS
        self.assertEqual(Device(hostname="Y").category, "")

    def test_list_filters_by_type_and_unclassified(self):
        tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.client.force_login(tech)
        Device.objects.create(hostname="MON-1", asset_type=kind("Monitor"))
        Device.objects.create(hostname="PC-1", asset_type=kind("Desktop"))
        Device.objects.create(hostname="MYSTERY")
        names = lambda q: [d.hostname for d in self.client.get(reverse("devices"), q).context["page"]]
        self.assertEqual(names({"type": kind("Monitor").pk}), ["MON-1"])
        self.assertEqual(names({"type": "none"}), ["MYSTERY"])
        self.assertEqual(names({"q": "desktop"}), ["PC-1"])
        page = self.client.get(reverse("devices")).content.decode()
        self.assertIn("Unclassified <span>1</span>", page)
        self.assertNotIn(">Printer <span>", page)  # types with nothing in them get no chip
