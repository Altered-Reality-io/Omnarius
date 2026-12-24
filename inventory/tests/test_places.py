from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory import places
from inventory.models import Device, DeviceStatus, Site


class SpiceworksLocationTests(TestCase):
    def test_deployed_location_wins_and_text_is_kept(self):
        self.assertEqual(places.read("Inventory", "LOCAL - HOME"), ("Remote", "", "Deployed"))
        self.assertEqual(places.read("Workstation Rack", "SERVER ROOM"), ("Office", "Workstation Rack", "Deployed"))
        self.assertEqual(places.read("", "SERVER ROOM"), ("Office", "Server Room", "Deployed"))
        self.assertEqual(places.read("Remote Home/Office", "NOT DEPLOYED"), ("Office", "", "Ready to Deploy"))
        self.assertEqual(places.read("1st Floor - IT", "NON-LOCAL - HOME"), ("Remote", "1st Floor - IT", "Deployed"))
        self.assertEqual(places.read("Emery's House", "Emery's House"), ("Remote", "Emery's House", "Deployed"))

    def test_location_text_alone(self):
        self.assertEqual(places.read("Remote / Home Ofiice", ""), ("Remote", "", ""))
        self.assertEqual(places.read("2nd Floor - Accounting", "", has_person=True),
                         ("Office", "2nd Floor - Accounting", "Deployed"))
        self.assertEqual(places.read("Invenotry", ""), ("Office", "", "Ready to Deploy"))
        self.assertEqual(places.read("Invenotry", "", has_person=True), ("Office", "", "Deployed"))
        self.assertEqual(places.read("OFFSITE BACKUP ROTATION", ""), ("Offsite backup", "", ""))
        self.assertEqual(places.read("Basement - MSE", ""), ("Office", "Basement - MSE", ""))
        self.assertEqual(places.read('"unknown"', ""), ("", "", ""))


class SiteTests(TestCase):
    def test_defaults_seeded_and_retired_status_gone(self):
        self.assertEqual(list(Site.objects.values_list("name", flat=True)), ["Office", "Remote"])
        names = set(DeviceStatus.objects.values_list("name", flat=True))
        self.assertTrue({"Lost", "Stolen", "Deployed", "Ready to Deploy"} <= names)
        self.assertNotIn("Retired", names)

    def test_list_filters_by_location_and_shows_it(self):
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))
        remote = Site.objects.get(name="Remote")
        Device.objects.create(hostname="L-HOME", site=remote)
        Device.objects.create(hostname="D-DESK", site=Site.objects.get(name="Office"), location="2nd Floor - Accounting")
        Device.objects.create(hostname="NOWHERE")
        names = lambda q: [d.hostname for d in self.client.get(reverse("devices"), q).context["page"]]
        self.assertEqual(names({"site": remote.pk}), ["L-HOME"])
        self.assertEqual(names({"site": "none"}), ["NOWHERE"])
        self.assertEqual(names({"q": "accounting"}), ["D-DESK"])
        self.assertContains(self.client.get(reverse("devices"), {"q": "accounting"}), "Office · 2nd Floor - Accounting")
