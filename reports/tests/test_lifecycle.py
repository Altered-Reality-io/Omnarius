import io
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from openpyxl import load_workbook

from accounts.models import User
from inventory.models import AssetType, Device
from reports.definitions import lifecycle_report, replacement_plan

TODAY = date(2026, 12, 3)


def kind(name):
    return AssetType.objects.get(name=name)


@mock.patch("django.utils.timezone.localdate", lambda *a: TODAY)
class LifecycleTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.client.force_login(self.tech)
        make = Device.objects.create
        make(hostname="PC-OLD", asset_type=kind("Desktop"), purchase_date=date(2020, 6, 1),
             purchase_price=Decimal("900"), warranty_expires=date(2023, 6, 1))
        make(hostname="PC-SOON", asset_type=kind("Desktop"), purchase_date=date(2022, 3, 1),
             purchase_price=Decimal("1100"), warranty_expires=date(2027, 1, 10))
        make(hostname="LCD-1", asset_type=kind("Monitor"), purchase_date=date(2021, 2, 1), purchase_price=Decimal("150"))
        make(hostname="LCD-2", asset_type=kind("Monitor"), purchase_date=date(2021, 5, 1))  # no price: average
        make(hostname="PC-NEW", asset_type=kind("Desktop"), purchase_date=date(2026, 1, 1))
        make(hostname="PC-NODATE", asset_type=kind("Desktop"))
        make(hostname="VM-1", asset_type=kind("Server"), is_virtual=True, purchase_date=date(2015, 1, 1))
        make(hostname="CABLE", asset_type=kind("Accessory"), purchase_date=date(2015, 1, 1))  # not tracked
        make(hostname="PC-GONE", asset_type=kind("Desktop"), retired=True, purchase_date=date(2015, 1, 1))

    def test_rows_states_and_warranty(self):
        rows = {r["hostname"]: r for r in lifecycle_report({})}
        self.assertEqual(set(rows), {"PC-OLD", "PC-SOON", "LCD-1", "LCD-2", "PC-NEW", "PC-NODATE"})
        self.assertEqual((rows["PC-OLD"]["state"], rows["PC-OLD"]["replace_by"], rows["PC-OLD"]["warranty"]),
                         ("bad", date(2025, 6, 1), "Expired"))
        self.assertEqual((rows["PC-SOON"]["state"], rows["PC-SOON"]["warranty"]), ("warn", "Ends in 38 days"))
        self.assertEqual(rows["LCD-1"]["replace_by"], date(2028, 2, 1))  # monitors: 7 years
        self.assertEqual((rows["PC-NEW"]["state"], rows["PC-NODATE"]["state"]), ("ok", "unknown"))
        self.assertEqual([r["hostname"] for r in lifecycle_report({"type": kind("Monitor")})], ["LCD-1", "LCD-2"])

    def test_replacement_plan(self):
        plan = replacement_plan(lifecycle_report({}))
        b = {x["label"]: x for x in plan["buckets"]}
        self.assertEqual(list(b), ["Overdue", "Rest of 2026", "2027", "2028"])
        self.assertEqual((b["Overdue"]["count"], b["Overdue"]["cost"]), (1, 900))
        self.assertEqual((b["2027"]["count"], b["2027"]["cost"], b["2027"]["guessed"]), (1, 1100, False))
        self.assertEqual((b["2028"]["count"], b["2028"]["cost"], b["2028"]["guessed"]), (2, 300, True))
        self.assertEqual(b["2028"]["types"], [("Monitor", 2)])
        self.assertEqual(plan["unknown"], 1)

    def test_types_with_no_prices_or_no_life(self):
        Device.objects.create(hostname="UPS-1", asset_type=kind("UPS"), purchase_date=date(2019, 1, 1))
        b = replacement_plan(lifecycle_report({}))["buckets"][0]
        self.assertEqual((b["count"], b["priced"], b["unpriced"], b["cost"]), (2, 1, 1, 900))
        self.assertContains(self.client.get(f"/reports/lifecycle/?type={kind('UPS').pk}"), "no prices")
        AssetType.objects.filter(name="Desktop").update(replace_years=0)  # 0 = not tracked
        self.assertNotIn("PC-OLD", [r["hostname"] for r in lifecycle_report({})])

    def test_page_exports_and_old_link(self):
        page = self.client.get("/reports/lifecycle/")
        self.assertContains(page, "Rest of 2026")
        self.assertContains(page, "~$300")
        self.assertContains(page, "$1,100")
        monitors = kind("Monitor").pk
        self.assertContains(self.client.get(f"/reports/lifecycle/?type={monitors}"), f'class="chip on" href="?type={monitors}"')
        self.assertNotContains(self.client.get(f"/reports/lifecycle/?type={monitors}"), "PC-OLD")
        self.assertRedirects(self.client.get("/reports/aging-hardware/?scope=all"), "/reports/lifecycle/?scope=all")
        wb = load_workbook(io.BytesIO(self.client.get("/reports/lifecycle/?format=xlsx").content))
        self.assertEqual(wb.sheetnames[1], "Replacement plan")
        self.assertEqual([c.value for c in wb["Replacement plan"][2]][:3], ["Overdue", 1, 900])
        self.assertTrue(self.client.get("/reports/lifecycle/?format=pdf").content.startswith(b"%PDF"))
