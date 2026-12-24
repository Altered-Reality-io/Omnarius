import tempfile
from datetime import date

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from agents import services as agent_services
from agents.ingest import apply_snapshot
from agents.models import Agent
from inventory.models import AssetType, Device, DeviceFile, DeviceStatus, Site
from tickets.models import Comment, Ticket


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class DeviceFormTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan", role=User.Role.ADMIN, first_name="Jordan")
        self.drew = User.objects.create_user("drew", email="drew.lane@example.com",
                                              display_name="Drew Lane")
        self.client.force_login(self.jordan)

    def add(self, **fields):
        data = {"hostname": "PRN-FRONTDESK", "asset_type": AssetType.objects.get(name="Printer").pk,
                "serial_number": "CNB1234",
                "owner": "Drew Lane <drew.lane@example.com>", "purchase_date": "2026-11-01",
                "purchase_price": "349.99", **fields}
        return self.client.post(reverse("device_new"), data)

    def test_add_a_device_by_hand(self):
        response = self.add()
        device = Device.objects.get(hostname="PRN-FRONTDESK")
        self.assertRedirects(response, reverse("device", args=[device.pk]))
        self.assertEqual((device.asset_type.name, device.primary_user, device.purchase_date),
                         ("Printer", self.drew, date(2026, 11, 1)))

    def test_duplicate_serial_is_refused(self):
        self.add()
        response = self.add(hostname="PRN-OTHER", serial_number="cnb1234")
        self.assertContains(response, "PRN-FRONTDESK already has this serial number")
        self.assertEqual(Device.objects.count(), 1)

    def test_unknown_owner_is_an_error(self):
        self.assertContains(self.add(owner="Nobody Atall"), "No one by that name or email")

    def test_edit_and_retire(self):
        self.add()
        device = Device.objects.get()
        self.client.post(reverse("device_edit", args=[device.pk]), {
            "hostname": "PRN-FRONTDESK", "serial_number": "CNB1234", "location": "Front desk", "retired": "on"})
        device.refresh_from_db()
        self.assertEqual((device.location, device.retired, device.primary_user), ("Front desk", True, None))
        self.assertEqual(device.retired_at, date.today())  # stamped when left blank

    def test_asset_fields_save_and_show(self):
        self.add(purchase_order="ITH_092818A", site=Site.objects.get(name="Remote").pk, warranty_expires="2021-09-30")
        device = Device.objects.get()
        self.assertEqual(device.purchase_order, "ITH_092818A")
        page = self.client.get(reverse("device", args=[device.pk]))
        for text in ("ITH_092818A", "Remote", "Sep 30, 2021", "(expired)"):
            self.assertContains(page, text)

    def test_list_shows_retired_only_when_asked(self):
        Device.objects.create(hostname="PC-ACTIVE")
        Device.objects.create(hostname="PC-OLD", retired=True, retired_notes="eCycled")
        names = lambda q: [d.hostname for d in self.client.get(reverse("devices") + q).context["page"]]
        self.assertEqual(names(""), ["PC-ACTIVE"])
        self.assertEqual(names("?status=retired"), ["PC-OLD"])
        self.assertEqual(names("?status=all"), ["PC-ACTIVE", "PC-OLD"])

    def test_status_seeded_set_and_filtered(self):
        names = list(DeviceStatus.objects.values_list("name", flat=True))
        self.assertEqual(names, ["Waiting for Prep", "Being Prepared", "Ready to Deploy", "Deployed", "Out for Repair",
                                 "Lost", "Stolen"])
        deployed = DeviceStatus.objects.get(name="Deployed")
        pc, spare = Device.objects.create(hostname="PC-1"), Device.objects.create(hostname="PC-SPARE")
        self.client.post(reverse("device_status", args=[pc.pk]), {"status": deployed.pk})
        pc.refresh_from_db()
        self.assertEqual(pc.status, deployed)
        self.assertContains(self.client.get(reverse("device", args=[pc.pk])), f'value="{deployed.pk}" selected')
        listed = lambda q: [d.hostname for d in self.client.get(reverse("devices") + q).context["page"]]
        self.assertEqual(listed(f"?life={deployed.pk}"), ["PC-1"])
        self.assertEqual(listed("?life=none"), ["PC-SPARE"])
        self.client.post(reverse("device_status", args=[pc.pk]), {"status": ""})
        pc.refresh_from_db()
        self.assertIsNone(pc.status)

    def test_delete_needs_the_name_typed(self):
        device = Device.objects.create(hostname="JUNK-01")
        self.client.post(reverse("device_delete", args=[device.pk]), {"confirm": "nope"})
        self.assertTrue(Device.objects.filter(pk=device.pk).exists())
        response = self.client.post(reverse("device_delete", args=[device.pk]), {"confirm": "junk-01"})
        self.assertRedirects(response, reverse("devices"))
        self.assertFalse(Device.objects.filter(pk=device.pk).exists())

    def test_delete_refused_with_files_or_a_live_agent(self):
        device = Device.objects.create(hostname="L-KEEP")
        DeviceFile.objects.create(device=device, filename="invoice.pdf",
                                  file=SimpleUploadedFile("invoice.pdf", b"%PDF"), size=4)
        self.client.post(reverse("device_delete", args=[device.pk]), {"confirm": "L-KEEP"})
        self.assertTrue(Device.objects.filter(pk=device.pk).exists())
        self.assertContains(self.client.get(reverse("device_edit", args=[device.pk])), "Retire it instead")

        linked = Device.objects.create(hostname="L-TICKETED")
        ticket = Ticket.objects.create(summary="Broken screen", requester=self.drew)
        ticket.devices.add(linked)
        self.client.post(reverse("device_delete", args=[linked.pk]), {"confirm": "L-TICKETED"})
        self.assertTrue(Device.objects.filter(pk=linked.pk).exists())

    def test_upload_and_delete_a_file(self):
        self.add()
        device = Device.objects.get()
        pdf = SimpleUploadedFile("ITH_261105A.pdf", b"%PDF-1.4 invoice", content_type="application/pdf")
        self.client.post(reverse("device_file_upload", args=[device.pk]), {"files": [pdf]})
        df = DeviceFile.objects.get(device=device)
        self.assertEqual((df.filename, df.uploaded_by, df.size), ("ITH_261105A.pdf", self.jordan, 16))
        page = self.client.get(reverse("device", args=[device.pk]))
        self.assertContains(page, "ITH_261105A.pdf")
        long_name = "x" * 240 + ".pdf"  # browser-supplied name and type
        odd = SimpleUploadedFile(long_name, b"x", content_type="text/plain" * 40)
        self.client.post(reverse("device_file_upload", args=[device.pk]), {"files": [odd]})
        self.assertEqual(DeviceFile.objects.filter(device=device).count(), 2)
        DeviceFile.objects.filter(filename__startswith="xxx").delete()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("device_file_delete", args=[df.pk]))
        self.assertFalse(DeviceFile.objects.exists())
        self.assertTrue(df.file.storage.exists(df.file.name))  # until cleanup_media
        from io import StringIO
        from django.core.management import call_command
        call_command("cleanup_media", stdout=StringIO())
        self.assertFalse(df.file.storage.exists(df.file.name))

    def test_agent_takes_over_a_hand_made_device_without_wiping_it(self):
        self.add(serial_number="5CG1234XYZ", hostname="L-NEWHIRE", asset_type=AssetType.objects.get(name="Laptop").pk,
                 location="Room 4")
        device = Device.objects.get()
        agent = Agent.objects.create(kind=Agent.Kind.NATIVE, uid="u1", serial_number="5CG1234XYZ",
                                     hostname="L-5CG1234XYZ")
        self.assertEqual(agent_services.match_device(agent), device)
        with override_settings(AGENT_AUTO_APPROVE_KNOWN_SERIAL=True):  # off by default
            self.assertTrue(agent_services.can_auto_approve(agent, device))
        apply_snapshot(device, {"computer": {"hostname": "L-5CG1234XYZ", "model": "EliteBook 840"}})
        device.refresh_from_db()
        self.assertEqual((device.hostname, device.model, device.asset_type.name, device.location, device.primary_user),
                         ("L-5CG1234XYZ", "EliteBook 840", "Laptop", "Room 4", self.drew))


class TicketDeviceTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan", role=User.Role.TECH, first_name="Jordan")
        self.drew = User.objects.create_user("drew", email="drew.lane@example.com",
                                              display_name="Drew Lane")
        self.laptop = Device.objects.create(hostname="L-DREW", serial_number="ABC123", primary_user=self.drew)
        self.ticket = Ticket.objects.create(summary="Screen flickers", requester=self.drew)
        self.client.force_login(self.jordan)

    def post(self, action="link"):
        return self.client.post(reverse("ticket_device", args=[self.ticket.pk]),
                                {"device": self.laptop.pk, "action": action})

    def test_link_and_unlink_leave_history(self):
        self.post()
        self.post()  # twice is still one link and one history line
        self.assertEqual(list(self.ticket.devices.all()), [self.laptop])
        self.post("unlink")
        self.assertFalse(self.ticket.devices.exists())
        events = list(self.ticket.comments.filter(kind=Comment.Kind.EVENT).values_list("body", flat=True))
        self.assertEqual(events, ["Linked device L-DREW", "Unlinked device L-DREW"])

    def test_search_finds_by_serial_or_user_and_skips_linked(self):
        url = reverse("ticket_device_search", args=[self.ticket.pk])
        self.assertContains(self.client.get(url, {"q": "abc1"}), "L-DREW")
        self.assertContains(self.client.get(url, {"q": "Drew"}), "L-DREW")
        self.post()
        self.assertNotContains(self.client.get(url, {"q": "abc1"}), "L-DREW")

    def test_ticket_page_offers_their_device(self):
        page = self.client.get(reverse("ticket", args=[self.ticket.pk]))
        self.assertContains(page, "L-DREW")
        self.assertContains(page, "assets</div>")  # offered as a suggestion...
        self.assertFalse(self.ticket.devices.exists())  # ...never linked on its own

    def test_no_suggestions_when_a_tech_is_the_requester(self):
        Device.objects.create(hostname="L-JORDAN", primary_user=self.jordan)
        ticket = Ticket.objects.create(summary="Upgrade the task server", requester=self.jordan)
        self.assertNotContains(self.client.get(reverse("ticket", args=[ticket.pk])), "L-JORDAN")

    def test_new_ticket_from_a_device(self):
        page = self.client.get(reverse("ticket_new"), {"device": self.laptop.pk})
        self.assertContains(page, "For device")
        self.client.post(reverse("ticket_new"), {"summary": "Battery swelling", "device": self.laptop.pk})
        ticket = Ticket.objects.get(summary="Battery swelling")
        self.assertEqual((list(ticket.devices.all()), ticket.requester), ([self.laptop], self.drew))
