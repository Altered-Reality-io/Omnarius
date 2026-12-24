import io
import json
from datetime import date

from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import User
from inventory.models import AssetType, Device, Software, SoftwareInstall
from reports import custom
from reports.models import SavedReport
from tickets.models import Category, Ticket


class CustomReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tech = User.objects.create_user("jordan", email="jordan@example.com", role=User.Role.TECH, first_name="Jordan")
        cls.vuln = Category.objects.create(name="Vulnerability Mgt")
        q3 = timezone.make_aware(timezone.datetime(2026, 8, 1, 9))
        for summary, category in (("Scan", cls.vuln), ("Toner jam", None)):
            t = Ticket.objects.create(summary=summary, category=category, assignee=cls.tech)
            Ticket.objects.filter(pk=t.pk).update(created_at=q3)
        old = Device.objects.create(hostname="PC-OLD", asset_type=AssetType.objects.get(name="Desktop"), os_name="Windows 7 Pro", memory_mb=4096)
        Device.objects.create(hostname="PC-NEW", asset_type=AssetType.objects.get(name="Laptop"), os_name="Windows 11 Pro", memory_mb=16384)
        Device.objects.create(hostname="PC-GONE", asset_type=AssetType.objects.get(name="Desktop"), retired=True)
        SoftwareInstall.objects.create(device=old, software=Software.objects.create(name="Java 8 Update 401"), version="8.0.4010")

    def setUp(self):
        self.client.force_login(self.tech)

    def test_filters(self):
        def hosts(spec):
            return sorted(r.get("hostname") for r in custom.run({"source": "devices", "columns": ["hostname"], **spec})[1])

        self.assertEqual(hosts({"filters": [{"field": "retired", "op": "false"}]}), ["PC-NEW", "PC-OLD"])
        self.assertEqual(hosts({"filters": [{"field": "memory_gb", "op": "gt", "value": "8"}]}), ["PC-NEW"])
        self.assertEqual(hosts({"match": "any", "filters": [{"field": "os_name", "op": "contains", "value": "7"},
                                                            {"field": "device_type", "op": "is", "value": "Laptop"}]}),
                         ["PC-NEW", "PC-OLD"])
        self.assertEqual(hosts({"filters": [{"field": "os_name", "op": "empty"}]}), ["PC-GONE"])

    def test_unknown_fields_and_ops_are_dropped(self):
        spec = custom.clean_spec({"source": "devices", "filters": [
            {"field": "password", "op": "is", "value": "x"}, {"field": "hostname", "op": "regex", "value": ".*"},
            {"field": "facts", "op": "contains", "value": "bitlocker"}], "columns": ["recovery_keys", "hostname"],
            "sort": "notes"})
        self.assertEqual((spec["filters"], spec["columns"], spec["sort"]), ([], ["hostname"], ""))
        self.assertEqual(custom.clean_spec({"source": "users"})["source"], "tickets")

    def test_relative_dates(self):
        self.assertEqual(custom.date_range("last_quarter", today=date(2026, 10, 30)), (date(2026, 7, 1), date(2026, 9, 30)))
        self.assertEqual(custom.date_range("this_quarter", today=date(2026, 12, 31)), (date(2026, 10, 1), date(2026, 12, 31)))
        self.assertEqual(custom.date_range("last_quarter", today=date(2026, 2, 1)), (date(2025, 10, 1), date(2025, 12, 31)))
        self.assertEqual(custom.date_range("last_year", today=date(2026, 2, 1)), (date(2025, 1, 1), date(2025, 12, 31)))

    def test_soc_style_report_save_run_export(self):
        spec = {"source": "tickets", "filters": [
            {"field": "category", "op": "is", "value": str(self.vuln.pk)},
            {"field": "created", "op": "between", "value": "2026-07-01", "value2": "2026-09-30"}],
            "columns": ["summary", "id", "latest_comment", "created", "closed", "days_open"], "sort": "created"}
        response = self.client.post("/reports/custom/new/", {"spec": json.dumps(spec), "name": "SOC", "action": "save"})
        saved = SavedReport.objects.get()
        self.assertRedirects(response, f"/reports/custom/{saved.pk}/", fetch_redirect_response=False)
        page = self.client.get(f"/reports/custom/{saved.pk}/").content.decode()
        self.assertIn("Scan", page)
        self.assertNotIn("Toner jam", page)
        self.assertContains(self.client.get("/reports/"), "SOC")

        xlsx = self.client.get(f"/reports/custom/{saved.pk}/?format=xlsx")
        ws = load_workbook(io.BytesIO(xlsx.content)).active
        self.assertEqual(ws["A1"].value, "SOC")
        self.assertIn("Category is Vulnerability Mgt", ws["A2"].value)
        self.assertEqual(ws["A5"].value, "Scan")
        pdf = self.client.post(f"/reports/custom/{saved.pk}/", {"spec": json.dumps(spec), "format": "pdf"})
        self.assertTrue(pdf.content.startswith(b"%PDF"))

    def test_software_source_and_delete(self):
        spec = {"source": "software", "filters": [{"field": "software", "op": "contains", "value": "java"}],
                "columns": ["software", "hostname"]}
        page = self.client.post("/reports/custom/new/", {"spec": json.dumps(spec)})
        self.assertContains(page, "PC-OLD")
        self.client.post("/reports/custom/new/", {"spec": json.dumps(spec), "name": "Java", "action": "save"})
        saved = SavedReport.objects.get(name="Java")
        self.client.post(f"/reports/custom/{saved.pk}/", {"spec": json.dumps(spec), "action": "delete"})
        self.assertFalse(SavedReport.objects.exists())


class ExportSafetyTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))

    def test_a_report_name_cannot_add_styles_to_the_pdf(self):
        from unittest import mock
        from reports import export
        spec = custom.default_spec("devices")
        name = 'x"\n}@page{background:url(file:///etc/passwd)}'
        with mock.patch.object(export, "no_fetching", wraps=export.no_fetching) as fetch:
            pdf = self.client.post("/reports/custom/new/", {"spec": json.dumps(spec), "name": name, "format": "pdf"})
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.assertFalse(fetch.called)  # the name stayed text
        with self.assertRaises(ValueError):
            export.no_fetching("file:///etc/passwd")

    def test_control_characters_dont_break_excel(self):
        Device.objects.create(hostname="PC-\x0bODD", notes="bell\x07")
        spec = custom.default_spec("devices")
        xlsx = self.client.post("/reports/custom/new/", {"spec": json.dumps(spec), "format": "xlsx"})
        ws = load_workbook(io.BytesIO(xlsx.content)).active
        self.assertIn("PC-ODD", [c.value for row in ws.iter_rows() for c in row])
