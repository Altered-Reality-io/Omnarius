from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory import assets
from inventory.models import AssetType, Device, DeviceEvent, DeviceStatus, Site
from tickets.models import Ticket

E = DeviceEvent.Kind


def kind(name):
    return AssetType.objects.get(name=name)


class BulkTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.avery = User.objects.create_user("avery", display_name="Avery Quinn", email="avery@example.com")
        self.robin = User.objects.create_user("robin", display_name="Robin Hale", email="robin@example.com")
        self.laptop = Device.objects.create(hostname="L-AVERY", asset_type=kind("Laptop"), primary_user=self.avery)
        self.dock = Device.objects.create(hostname="DOCK-1", asset_type=kind("Dock"))
        self.mon = Device.objects.create(hostname="LCD-1", asset_type=kind("Monitor"))
        assets.attach(self.dock, self.laptop)
        self.client.force_login(self.tech)

    def test_give_counts_a_dock_that_moved_with_its_laptop_as_given(self):
        page = self.post(self.dock, self.laptop, action="assign", owner="robin@example.com")
        self.assertContains(page, "Gave 2 assets to Robin Hale.")

    def post(self, *devices, **data):
        return self.client.post(reverse("device_bulk"), {"pick": [d.pk for d in devices], **data}, follow=True)

    def reload(self):
        for d in (self.laptop, self.dock, self.mon):
            d.refresh_from_db()

    def test_status_and_location_are_set_and_logged(self):
        deployed, remote = DeviceStatus.objects.get(name="Deployed"), Site.objects.get(name="Remote")
        response = self.post(self.laptop, self.mon, action="status", status=deployed.pk)
        self.assertContains(response, "Status Deployed on 2 assets.")
        self.post(self.laptop, self.mon, action="site", site=remote.pk)
        self.reload()
        self.assertEqual((self.laptop.status, self.mon.site, self.dock.status), (deployed, remote, None))
        self.assertTrue(self.mon.events.filter(kind=E.LOCATION, by=self.tech, detail="Not set → Remote").exists())
        self.post(self.mon, action="site", site="none")
        self.mon.refresh_from_db()
        self.assertIsNone(self.mon.site)

    def test_an_empty_pick_changes_nothing(self):
        self.assertContains(self.post(self.mon, action="status", status=""), "Pick a status.")
        self.assertContains(self.client.post(reverse("device_bulk"), {"action": "status", "status": "none"}, follow=True),
                            "Tick some assets first.")

    def test_giving_a_computer_and_its_dock_together_keeps_them_together(self):
        # The dock comes first in the post; the computer must still go first so the dock follows it.
        response = self.post(self.dock, self.laptop, action="assign", owner="Robin Hale <robin@example.com>")
        self.assertContains(response, "Gave 2 assets to Robin Hale")
        self.reload()
        self.assertEqual((self.laptop.primary_user, self.dock.primary_user, self.dock.attached_to),
                         (self.robin, self.robin, self.laptop))

    def test_giving_an_attached_accessory_away_takes_it_off_the_computer(self):
        self.post(self.dock, action="assign", owner="robin@example.com")
        self.reload()
        self.assertEqual((self.dock.primary_user, self.dock.attached_to), (self.robin, None))
        self.assertEqual(self.laptop.primary_user, self.avery)

    def test_unknown_person_is_refused(self):
        self.assertContains(self.post(self.mon, action="assign", owner="Nobody"), "No one called Nobody.")

    def test_retire_and_bring_back(self):
        self.post(self.laptop, action="retire", retired_notes="eCycled")
        self.reload()
        self.assertTrue(self.laptop.retired)
        self.assertEqual(self.laptop.retired_notes, "eCycled")
        self.assertIsNone(self.dock.attached_to)  # retiring the computer lets go of the dock
        self.post(self.laptop, action="restore")
        self.reload()
        self.assertFalse(self.laptop.retired)
        self.assertEqual(list(self.laptop.events.values_list("kind", flat=True))[:2], [E.RESTORED, E.RETIRED])

    def test_all_matching_uses_the_lists_filters(self):
        response = self.client.post(reverse("device_bulk"), {
            "all_matching": "1", "filters": f"type={kind('Monitor').pk}", "back": f"type={kind('Monitor').pk}",
            "action": "site", "site": Site.objects.get(name="Office").pk})
        self.assertRedirects(response, reverse("devices") + f"?type={kind('Monitor').pk}", fetch_redirect_response=False)
        self.reload()
        self.assertEqual((self.mon.site.name, self.laptop.site, self.dock.site), ("Office", None, None))

    def test_new_ticket_for_several_assets(self):
        response = self.post(self.laptop, self.dock, action="ticket")
        self.assertContains(response, "For 2 assets")
        self.assertContains(response, "Blank = Avery Quinn")  # both are Avery's
        self.client.post(reverse("ticket_new"), {"summary": "Dock flaky", "device": [self.laptop.pk, self.dock.pk]})
        ticket = Ticket.objects.get(summary="Dock flaky")
        self.assertEqual((set(ticket.devices.all()), ticket.requester), ({self.laptop, self.dock}, self.avery))

    def test_list_has_the_bar_and_boxes(self):
        page = self.client.get(reverse("devices")).content.decode()
        self.assertIn('id="bulk"', page)
        self.assertIn(f'name="pick" value="{self.mon.pk}" form="bulk"', page)

    def test_edit_form_logs_a_location_change(self):
        self.client.post(reverse("device_edit", args=[self.mon.pk]), {
            "hostname": "LCD-1", "asset_type": kind("Monitor").pk, "site": Site.objects.get(name="Office").pk})
        self.assertTrue(self.mon.events.filter(kind=E.LOCATION, detail="Not set → Office").exists())

    def test_end_users_cant_bulk(self):
        self.client.force_login(self.avery)
        self.assertEqual(self.client.post(reverse("device_bulk"), {"pick": [self.mon.pk], "action": "retire"}).status_code, 403)
