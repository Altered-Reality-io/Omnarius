import io
from datetime import date, timedelta
from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import User
from inventory.models import AssetType, Device, Disk
from reports import lifecycle
from reports.views import quarter_bounds, quarters
from tickets.models import Category, Comment, Ticket


def os_device(name, version="", build=""):
    return SimpleNamespace(os_name=name, os_version=version, os_build=build)


class LifecycleTests(TestCase):
    def test_support_dates(self):
        self.assertEqual(lifecycle.support(os_device("Windows 10 Pro", "10.0.19045"))[1], date(2025, 10, 14))
        self.assertEqual(lifecycle.support(os_device("Windows 11 Pro", build="26200.9711"))[:2],
                         ("Windows 11 25H2", date(2027, 10, 12)))
        self.assertEqual(lifecycle.support(os_device("Windows 11 Enterprise", "10.0.26100"))[1], date(2027, 10, 12))
        self.assertEqual(lifecycle.support(os_device("Windows Server 2012 R2"))[1], date(2023, 10, 10))
        self.assertEqual(lifecycle.support(os_device("Windows 7 Pro"))[1], date(2020, 1, 14))
        self.assertIsNone(lifecycle.support(os_device("Windows 11 Pro", "10.0.26300"))[1])

    def test_quarters(self):
        self.assertEqual(quarter_bounds(2026, 3), (date(2026, 7, 1), date(2026, 9, 30)))
        self.assertEqual(quarter_bounds(2026, 4), (date(2026, 10, 1), date(2026, 12, 31)))
        q = quarters(date(2026, 1, 15), 3)
        self.assertEqual([x["label"] for x in q], ["2026 Q1", "2025 Q4", "2025 Q3"])


class ReportViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tech = User.objects.create_user("jordan", email="jordan@example.com", role=User.Role.TECH)
        vuln = Category.objects.create(name="Vulnerability Mgt")
        other = Category.objects.create(name="Printers")
        parent = Ticket.objects.create(summary="2026 QTR3 Vulnerability Scan", category=vuln)
        child = Ticket.objects.create(summary="VPN - SITE2", category=vuln, parent=parent, description="TCP Timestamps",
                                      status=Ticket.Status.CLOSED, closed_at=timezone.now())
        Ticket.objects.create(summary="Printer jam", category=other)
        Ticket.objects.filter(pk__in=[parent.pk, child.pk]).update(created_at=timezone.make_aware(
            timezone.datetime(2026, 9, 23, 10)))
        Comment.objects.create(ticket=child, body="Attachment:", kind=Comment.Kind.COMMENT)
        Comment.objects.create(ticket=child, body="Ticket closed: Leaving as-is, low risk.", kind=Comment.Kind.EVENT)
        Comment.objects.create(ticket=child, body="Assigned to Riley.", kind=Comment.Kind.EVENT)
        cls.child = child

        pc = Device.objects.create(hostname="D-OLD10", asset_type=AssetType.objects.get(name="Desktop"), os_name="Windows 10 Pro",
                                   os_version="10.0.19045", last_seen_at=timezone.now(),
                                   purchase_date=date.today() - timedelta(days=6 * 365))
        Disk.objects.create(device=pc, name="C:", size_bytes=256 * 1024 ** 3, free_bytes=10 * 1024 ** 3)
        Device.objects.create(hostname="D-GHOST", asset_type=AssetType.objects.get(name="Desktop"), os_name="Windows XP Pro",
                              last_seen_at=timezone.now() - timedelta(days=2000))

    def setUp(self):
        self.client.force_login(self.tech)

    def test_index_and_every_report_render(self):
        page = self.client.get("/reports/")
        self.assertContains(page, "Tickets by category")
        for slug in ("tickets-by-category", "os-support", "low-disk", "drive-health", "security",
                     "lifecycle", "stale-devices", "agent-rollout"):
            self.assertEqual(self.client.get(f"/reports/{slug}/").status_code, 200, slug)

    def test_soc_report_filters_and_latest_comment(self):
        page = self.client.get("/reports/tickets-by-category/?start=2026-07-01&end=2026-09-30").content.decode()
        self.assertIn("VPN - SITE2", page)
        self.assertIn("Leaving as-is, low risk.", page)
        self.assertNotIn("Printer jam", page)
        self.assertNotIn("Assigned to Riley", page)

    def test_soc_excel_and_pdf(self):
        url = "/reports/tickets-by-category/?start=2026-07-01&end=2026-09-30"
        xlsx = self.client.get(url + "&format=xlsx")
        self.assertIn("tickets-by-category_2026-07-01_to_2026-09-30.xlsx", xlsx["Content-Disposition"])
        ws = load_workbook(io.BytesIO(xlsx.content)).active
        self.assertEqual([c.value for c in ws[4]][:2], ["Summary", "Ticket #"])
        self.assertIn(self.child.pk, [ws.cell(row=r, column=2).value for r in range(5, ws.max_row + 1)])
        pdf = self.client.get(url + "&format=pdf")
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))

    def test_inventory_scope_hides_ghosts(self):
        active = self.client.get("/reports/os-support/").content.decode()
        self.assertIn("D-OLD10", active)
        self.assertNotIn("D-GHOST", active)
        self.assertIn("D-GHOST", self.client.get("/reports/os-support/?scope=all").content.decode())
        self.assertContains(self.client.get("/reports/low-disk/"), "D-OLD10")
        self.assertContains(self.client.get("/reports/lifecycle/"), "D-OLD10")

    def test_security_report_shows_linux_encryption(self):
        from reports.definitions import security
        pc = Device.objects.create(hostname="LNX-1", asset_type=AssetType.objects.get(name="Server"),
                                   os_name="Ubuntu 24.04", facts={"source": "linux"})
        Disk.objects.create(device=pc, name="/", bitlocker="On (LUKS)")
        row = next(r for r in security({"scope": "all"}) if r["hostname"] == "LNX-1")
        self.assertEqual(row["Disk encryption"], "On (LUKS)")

    def test_end_users_cannot_see_reports(self):
        self.client.force_login(User.objects.create_user("bob", email="bob@example.com"))
        self.assertNotEqual(self.client.get("/reports/").status_code, 200)


class RenamedReportTests(TestCase):
    def test_old_address_still_works(self):
        tech = User.objects.create_user("renamed-tech", role=User.Role.TECH)
        self.client.force_login(tech)
        response = self.client.get("/reports/vulnerability-scans/?start=2026-07-01&end=2026-09-30")
        self.assertRedirects(response, "/reports/tickets-by-category/?start=2026-07-01&end=2026-09-30",
                             fetch_redirect_response=False)
