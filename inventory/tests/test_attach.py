from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory import assets
from inventory.models import AssetType, Device, DeviceEvent

E = DeviceEvent.Kind


def kind(name):
    return AssetType.objects.get(name=name)


class AttachTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.avery = User.objects.create_user("avery", display_name="Avery Quinn", email="avery@example.com")
        self.robin = User.objects.create_user("robin", display_name="Robin Hale", email="robin@example.com")
        self.laptop = Device.objects.create(hostname="L-AVERY", asset_type=kind("Laptop"), primary_user=self.avery)
        self.dock = Device.objects.create(hostname="DOCK-1", asset_type=kind("Dock"))
        self.monitor = Device.objects.create(hostname="LCD-1", asset_type=kind("Monitor"), primary_user=self.robin)
        self.client.force_login(self.tech)

    def reload(self, *devices):
        for d in devices:
            d.refresh_from_db()

    def test_attached_item_takes_the_computers_person(self):
        assets.attach(self.dock, self.laptop, self.tech)
        self.reload(self.dock)
        self.assertEqual((self.dock.attached_to, self.dock.primary_user), (self.laptop, self.avery))
        self.assertEqual(list(self.dock.events.values_list("kind", flat=True)), [E.ASSIGNED, E.ATTACHED])

    def test_assigning_the_computer_brings_everything_along(self):
        assets.attach(self.dock, self.laptop)
        assets.attach(self.monitor, self.laptop)
        moved = assets.assign(self.laptop, self.robin, self.tech)
        self.reload(self.dock, self.monitor, self.laptop)
        self.assertEqual({d.hostname for d in moved}, {"DOCK-1", "LCD-1"})  # attaching made the monitor Avery's
        self.assertEqual((self.laptop.primary_user, self.dock.primary_user, self.monitor.primary_user),
                         (self.robin, self.robin, self.robin))
        self.assertTrue(self.dock.events.filter(kind=E.ASSIGNED, person=self.robin, detail="with L-AVERY").exists())

    def test_edit_form_owner_change_cascades_and_logs(self):
        assets.attach(self.dock, self.laptop)
        response = self.client.post(reverse("device_edit", args=[self.laptop.pk]), {
            "hostname": "L-AVERY", "asset_type": kind("Laptop").pk, "owner": "Robin Hale <robin@example.com>"})
        self.assertRedirects(response, reverse("device", args=[self.laptop.pk]), fetch_redirect_response=False)
        self.reload(self.dock, self.laptop)
        self.assertEqual((self.laptop.primary_user, self.dock.primary_user), (self.robin, self.robin))
        self.assertTrue(self.laptop.events.filter(kind=E.ASSIGNED, person=self.robin, by=self.tech).exists())

    def test_detach_keeps_the_person(self):
        assets.attach(self.dock, self.laptop)
        self.client.post(reverse("device_detach", args=[self.dock.pk]))
        self.reload(self.dock)
        self.assertEqual((self.dock.attached_to, self.dock.primary_user), (None, self.avery))
        self.assertEqual(self.dock.events.first().kind, E.DETACHED)

    def test_only_accessories_attach_to_computers(self):
        desktop = Device.objects.create(hostname="D-1", asset_type=kind("Desktop"))
        with self.assertRaises(assets.AttachError):
            assets.attach(desktop, self.laptop)  # computer onto computer
        with self.assertRaises(assets.AttachError):
            assets.attach(self.dock, self.monitor)  # onto a non-computer
        response = self.client.post(reverse("device_attach", args=[self.laptop.pk]), {"other": desktop.pk}, follow=True)
        self.assertContains(response, "is a computer itself")
        self.assertIsNone(Device.objects.get(pk=desktop.pk).attached_to)

    def test_attach_works_from_either_page(self):
        self.client.post(reverse("device_attach", args=[self.dock.pk]), {"other": self.laptop.pk})
        self.reload(self.dock)
        self.assertEqual(self.dock.attached_to, self.laptop)
        self.client.post(reverse("device_attach", args=[self.laptop.pk]), {"other": self.monitor.pk})
        self.reload(self.monitor)
        self.assertEqual((self.monitor.attached_to, self.monitor.primary_user), (self.laptop, self.avery))

    def test_next_must_stay_on_this_site(self):
        evil = self.client.post(reverse("device_attach", args=[self.dock.pk]),
                                {"other": self.laptop.pk, "next": "https://evil.example/x"})
        self.assertEqual(evil["Location"], reverse("device", args=[self.dock.pk]) + "#attached")
        ours = self.client.post(reverse("device_detach", args=[self.dock.pk]), {"next": "/inventory/?q=x"})
        self.assertEqual(ours["Location"], "/inventory/?q=x")

    def test_retiring_lets_go(self):
        assets.attach(self.dock, self.laptop)
        self.client.post(reverse("device_edit", args=[self.laptop.pk]), {
            "hostname": "L-AVERY", "asset_type": kind("Laptop").pk, "owner": "Avery Quinn <avery@example.com>",
            "retired": "on"})
        self.reload(self.dock, self.laptop)
        self.assertTrue(self.laptop.retired)
        self.assertEqual((self.dock.attached_to, self.dock.primary_user), (None, self.avery))  # stays on the desk

    def test_device_page_shows_both_sides_and_history(self):
        assets.attach(self.dock, self.laptop, self.tech)
        page = self.client.get(reverse("device", args=[self.laptop.pk])).content.decode()
        self.assertIn("DOCK-1", page)
        self.assertIn("they follow Avery Quinn", page)
        page = self.client.get(reverse("device", args=[self.dock.pk])).content.decode()
        self.assertIn("Attached to", page)
        self.assertIn("L-AVERY", page)
        self.assertIn("Assigned to", page)

    def test_page_suggests_the_persons_loose_items(self):
        spare = Device.objects.create(hostname="LCD-AVERY", asset_type=kind("Monitor"), primary_user=self.avery)
        page = self.client.get(reverse("device", args=[self.laptop.pk]))
        self.assertIn(spare, list(page.context["attach_suggest"]))
        found = self.client.get(reverse("attach_search", args=[self.laptop.pk]), {"q": "lcd"}).context["found"]
        self.assertEqual({d.hostname for d in found}, {"LCD-1", "LCD-AVERY"})


class SuggestedLinksTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.one = User.objects.create_user("one", display_name="One Computer")
        self.two = User.objects.create_user("two", display_name="Two Computers")
        self.pc = Device.objects.create(hostname="PC-ONE", asset_type=kind("Desktop"), primary_user=self.one)
        for n in (1, 2):
            Device.objects.create(hostname=f"PC-TWO-{n}", asset_type=kind("Laptop"), primary_user=self.two)
        self.sure = Device.objects.create(hostname="LCD-ONE", asset_type=kind("Monitor"), primary_user=self.one)
        self.unsure = Device.objects.create(hostname="LCD-TWO", asset_type=kind("Monitor"), primary_user=self.two)
        Device.objects.create(hostname="PRN-ONE", asset_type=kind("Printer"), primary_user=self.one)  # not an accessory
        self.client.force_login(self.tech)

    def test_lists_and_attaches_sure_matches_only(self):
        rows = self.client.get(reverse("suggested_links")).context["rows"]
        self.assertEqual([(i.hostname, len(pcs)) for i, pcs in rows], [("LCD-ONE", 1), ("LCD-TWO", 2)])
        self.client.post(reverse("suggested_links"), {"action": "all_sure"})
        self.sure.refresh_from_db()
        self.unsure.refresh_from_db()
        self.assertEqual((self.sure.attached_to, self.unsure.attached_to), (self.pc, None))


class PeopleTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.avery = User.objects.create_user("avery", display_name="Avery Quinn", email="avery@example.com")
        User.objects.create_user("ghost", display_name="Old Requester", email="old@example.com")
        self.laptop = Device.objects.create(hostname="L-AVERY", asset_type=kind("Laptop"), primary_user=self.avery)
        self.dock = Device.objects.create(hostname="DOCK-1", asset_type=kind("Dock"), primary_user=self.avery)
        self.spare = Device.objects.create(hostname="LCD-HOME", asset_type=kind("Monitor"), primary_user=self.avery)
        assets.attach(self.dock, self.laptop)
        self.client.force_login(self.tech)

    def test_list_shows_people_with_equipment_and_search_finds_anyone(self):
        listed = [str(p) for p in self.client.get(reverse("people")).context["people"]]
        self.assertEqual(listed, ["Avery Quinn"])
        found = [str(p) for p in self.client.get(reverse("people"), {"q": "old"}).context["people"]]
        self.assertEqual(found, ["Old Requester"])

    def test_person_page_groups_by_computer(self):
        response = self.client.get(reverse("person", args=[self.avery.pk]))
        self.assertEqual([(pc.hostname, [d.hostname for d in items]) for pc, items in response.context["sets"]],
                         [("L-AVERY", ["DOCK-1"])])
        self.assertEqual([d.hostname for d in response.context["loose"]], ["LCD-HOME"])

    def test_end_users_cant_see_people(self):
        self.client.force_login(self.avery)
        self.assertEqual(self.client.get(reverse("people")).status_code, 403)
