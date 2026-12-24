from django.test import TestCase

from accounts.models import User
from tickets import services
from tickets.models import Category, Ticket


class SubticketTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.jordan = User.objects.create_user("jordan", email="jordan@example.com", role=User.Role.TECH, first_name="Jordan")
        cls.riley = User.objects.create_user("riley", email="riley@example.com", role=User.Role.TECH, first_name="Riley")
        cls.category = Category.objects.create(name="Security")
        cls.scan = Ticket.objects.create(summary="2026 QTR3 Vulnerability Scan", requester=cls.jordan,
                                         assignee=cls.riley, category=cls.category, priority=1)

    def setUp(self):
        self.client.force_login(self.jordan)

    def test_next_period(self):
        self.assertEqual(services.next_period("2026 QTR3 Vulnerability Scan"), "2026 QTR4 Vulnerability Scan")
        self.assertEqual(services.next_period("2026 QTR4 Vulnerability Scan"), "2027 QTR1 Vulnerability Scan")
        self.assertEqual(services.next_period("SFTP1 - 2024 Q3 scan"), "SFTP1 - 2024 Q4 scan")
        self.assertEqual(services.next_period("VPN - SITE2 - 203.0.113.10"), "VPN - SITE2 - 203.0.113.10")

    def test_add_subticket_inherits_from_parent(self):
        response = self.client.post("/tickets/new/", {"parent": self.scan.pk, "summary": "VPN - SITE2",
                                                      "priority": "1", "category": self.category.pk,
                                                      "assignee": self.riley.pk})
        self.assertRedirects(response, f"/tickets/{self.scan.pk}/", fetch_redirect_response=False)
        child = self.scan.subtickets.get()
        self.assertEqual((child.requester, child.assignee, child.category), (self.jordan, self.riley, self.category))
        self.assertTrue(self.scan.comments.filter(body__startswith=f"Added sub-ticket #{child.pk}").exists())

    def test_form_prefills_from_parent(self):
        page = self.client.get(f"/tickets/new/?parent={self.scan.pk}").content.decode()
        self.assertIn("New sub-ticket", page)
        self.assertIn(f'<option value="{self.riley.pk}" selected>', page)

    def test_progress_close_all_and_last_one_hint(self):
        a = services.add_subticket(self.scan, self.jordan, summary="AV - AV1")
        b = services.add_subticket(self.scan, self.jordan, summary="FTP - SFTP01")
        page = self.client.get(f"/tickets/{self.scan.pk}/").content.decode()
        self.assertIn("0 / 2", page)

        self.client.post(f"/tickets/{a.pk}/update/", {"field": "status", "value": "closed"})
        response = self.client.post(f"/tickets/{b.pk}/update/", {"field": "status", "value": "closed"}, follow=True)
        self.assertContains(response, f"last open sub-ticket of #{self.scan.pk}")
        self.assertContains(self.client.get(f"/tickets/{self.scan.pk}/"), "2 / 2")

        c = services.add_subticket(self.scan, self.jordan, summary="RDP - RDG1")
        response = self.client.post(f"/tickets/{self.scan.pk}/update/", {"field": "status", "value": "closed"},
                                    follow=True)
        self.assertContains(response, "1 sub-ticket still open")
        self.client.post(f"/tickets/{self.scan.pk}/close-subtickets/")
        c.refresh_from_db()
        self.assertEqual(c.status, Ticket.Status.CLOSED)

    def test_queue_shows_badge(self):
        services.add_subticket(self.scan, self.jordan, summary="AV - AV1")
        page = self.client.get("/?view=all").content.decode()
        self.assertIn("0/1", page)
        self.assertIn(f"sub-ticket of #{self.scan.pk}", page)

    def test_clone_with_subtickets(self):
        services.add_subticket(self.scan, self.jordan, summary="AV - AV1 - 203.0.113.254")
        services.add_subticket(self.scan, self.jordan, summary="2026 QTR3 PORTAL WEB SERVER")
        self.scan.subtickets.update(status=Ticket.Status.CLOSED)
        self.scan.status = Ticket.Status.CLOSED
        self.scan.save()

        page = self.client.get(f"/tickets/{self.scan.pk}/clone/").content.decode()
        self.assertIn('value="2026 QTR4 Vulnerability Scan"', page)
        response = self.client.post(f"/tickets/{self.scan.pk}/clone/",
                                    {"summary": "2026 QTR4 Vulnerability Scan", "subtickets": "on"})
        clone = Ticket.objects.get(summary="2026 QTR4 Vulnerability Scan")
        self.assertRedirects(response, f"/tickets/{clone.pk}/", fetch_redirect_response=False)
        self.assertEqual((clone.status, clone.assignee, clone.priority), (Ticket.Status.OPEN, self.riley, 1))
        self.assertEqual(sorted(clone.subtickets.values_list("summary", flat=True)),
                         ["2026 QTR4 PORTAL WEB SERVER", "AV - AV1 - 203.0.113.254"])
        self.assertFalse(clone.subtickets.exclude(status=Ticket.Status.OPEN).exists())
        self.assertEqual(self.scan.subtickets.count(), 2)  # the original is untouched
