import tempfile
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from accounts.models import User
from inventory.models import Device
from tickets import services
from tickets.models import Attachment, Ticket
from tickets.templatetags.helpdesk import ticket_links


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class NewTicketAttachmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tech = User.objects.create_user("tech", email="tech@example.com", role=User.Role.TECH)
        cls.parent = Ticket.objects.create(summary="Quarterly scan", requester=cls.tech)

    def setUp(self):
        self.client.force_login(self.tech)

    def test_new_ticket_keeps_its_files_under_the_description(self):
        self.client.post("/tickets/new/", {"summary": "Printer jam", "files": [
            SimpleUploadedFile("jam.png", b"png", content_type="image/png")]})
        ticket = Ticket.objects.get(summary="Printer jam")
        attachment = Attachment.objects.get(ticket=ticket)
        self.assertEqual((attachment.filename, attachment.comment, attachment.uploaded_by), ("jam.png", None, self.tech))

    def test_sub_ticket_gets_the_files_not_the_parent(self):
        self.client.post("/tickets/new/", {"parent": self.parent.pk, "summary": "EMAIL - host", "files": [
            SimpleUploadedFile("scan.pdf", b"%PDF", content_type="application/pdf")]})
        child = Ticket.objects.get(summary="EMAIL - host")
        self.assertEqual(child.attachments.count(), 1)
        self.assertEqual(self.parent.attachments.count(), 0)

    def test_too_big_saves_nothing_and_keeps_the_typing(self):
        with mock.patch.object(services, "MAX_UPLOAD_BYTES", 2):
            response = self.client.post("/tickets/new/", {"summary": "Big one", "description": "details here",
                                                          "files": [SimpleUploadedFile("big.bin", b"12345")]})
        self.assertFalse(Ticket.objects.filter(summary="Big one").exists())
        self.assertContains(response, "details here")
        self.assertContains(response, 'value="Big one"')


class TicketPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tech = User.objects.create_user("tech", email="tech@example.com", role=User.Role.TECH)
        cls.parent = Ticket.objects.create(summary="Quarterly scan", requester=cls.tech)

    def setUp(self):
        self.client.force_login(self.tech)

    def test_sub_ticket_event_links_to_the_sub_ticket(self):
        child = services.add_subticket(self.parent, self.tech, summary="AV - host")
        html = self.client.get(f"/tickets/{self.parent.pk}/").content.decode()
        self.assertIn(f'<a class="link" href="/tickets/{child.pk}/">#{child.pk}</a>', html)

    def test_ticket_links_escapes_the_rest(self):
        self.assertEqual(ticket_links("Added sub-ticket #12: <b>x</b>"),
                         'Added sub-ticket <a class="link" href="/tickets/12/">#12</a>: &lt;b&gt;x&lt;/b&gt;')

    def test_device_search_does_not_inherit_the_page_swap(self):
        # The page wrapper selects #ticket out of every htmx response; the search results
        # have none, so inheriting it swapped the results box away (nothing ever showed).
        html = self.client.get(f"/tickets/{self.parent.pk}/").content.decode()
        self.assertIn('hx-select="unset" hx-select-oob="unset" hx-swap="innerHTML"', html)

    def test_device_search_finds_by_hostname(self):
        Device.objects.create(hostname="pl-abc12")
        response = self.client.get(f"/tickets/{self.parent.pk}/device-search/", {"q": "PL-ABC12"})
        self.assertContains(response, "pl-abc12")
