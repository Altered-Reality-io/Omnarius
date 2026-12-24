from datetime import date

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory.models import AssetType, CustomField, Device
from reports import custom as reports


def kind(name):
    return AssetType.objects.get(name=name)


class CustomFieldTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))
        self.via = CustomField.objects.create(name="Connects to office via")
        self.win11 = CustomField.objects.create(name="Windows 11 capable", kind=CustomField.Kind.CHOICE,
                                                choices="Yes\nNo\nMaybe")
        self.win11.types.set([kind("Laptop"), kind("Desktop")])
        self.maint = CustomField.objects.create(name="Last maintenance", kind=CustomField.Kind.DATE)
        self.badge = CustomField.objects.create(name="Badge reader", kind=CustomField.Kind.YESNO)
        self.cost = CustomField.objects.create(name="Monthly cost", kind=CustomField.Kind.NUMBER)
        self.laptop = Device.objects.create(hostname="L-1", asset_type=kind("Laptop"))

    def edit(self, device, **data):
        return self.client.post(reverse("device_edit", args=[device.pk]),
                                {"hostname": device.hostname, "asset_type": device.asset_type_id, **data})

    def test_values_save_as_json_and_show(self):
        self.edit(self.laptop, **{f"custom_{self.via.key}": "VPN", f"custom_{self.win11.key}": "Yes",
                                  f"custom_{self.maint.key}": "2025-10-22", f"custom_{self.badge.key}": "no",
                                  f"custom_{self.cost.key}": "12.50"})
        self.laptop.refresh_from_db()
        self.assertEqual(self.laptop.custom, {self.via.key: "VPN", self.win11.key: "Yes", self.maint.key: "2025-10-22",
                                              self.badge.key: False, self.cost.key: 12.5})
        page = self.client.get(reverse("device", args=[self.laptop.pk])).content.decode()
        for text in ("Connects to office via", "VPN", "Oct 22, 2025", "Badge reader", "12.5"):
            self.assertIn(text, page)

    def test_clearing_removes_the_key_and_untouched_fields_survive(self):
        self.laptop.custom = {self.via.key: "VPN", self.maint.key: "2025-10-22"}
        self.laptop.save()
        form_page = self.client.get(reverse("device_edit", args=[self.laptop.pk]))
        self.assertContains(form_page, 'value="VPN"')
        # The page sends what each field showed; only the cleared one changed.
        self.edit(self.laptop, **{f"custom_{self.via.key}": "", f"initial-custom_{self.via.key}": "VPN",
                                  f"custom_{self.maint.key}": "2025-10-22",
                                  f"initial-custom_{self.maint.key}": "2025-10-22"})
        self.laptop.refresh_from_db()
        self.assertEqual(self.laptop.custom, {self.maint.key: "2025-10-22"})

    def test_a_post_without_the_field_leaves_its_value(self):
        self.laptop.custom = {self.via.key: "VPN"}
        self.laptop.save()
        self.edit(self.laptop, location="Desk 4")
        self.laptop.refresh_from_db()
        self.assertEqual(self.laptop.custom, {self.via.key: "VPN"})

    def test_form_tags_fields_with_their_types(self):
        page = self.client.get(reverse("device_new")).content.decode()
        ids = sorted((kind("Laptop").pk, kind("Desktop").pk))
        self.assertIn(f'data-types="{ids[0]} {ids[1]}"', page)
        self.assertIn(f'list="list-{self.via.key}"', page)
        self.assertIn(f'<datalist id="list-{self.via.key}">', page)
        self.assertIn('data-types=""', page)  # every type

    def test_reports_filter_and_show_custom_fields(self):
        Device.objects.create(hostname="OLD", custom={self.maint.key: "2020-01-05", self.win11.key: "No",
                                                     self.badge.key: True})
        Device.objects.create(hostname="NEW", custom={self.maint.key: "2025-06-01", self.win11.key: "Yes"})
        Device.objects.create(hostname="NONE")

        def names(*filters):
            spec = {"source": "devices", "columns": ["hostname", f"cf_{self.maint.key}"], "sort": "hostname",
                    "filters": list(filters)}
            return [r["hostname"] for r in reports.run(spec)[1]]

        maint, win, badge = f"cf_{self.maint.key}", f"cf_{self.win11.key}", f"cf_{self.badge.key}"
        self.assertEqual(names({"field": maint, "op": "before", "value": "2024-01-01"}), ["OLD"])
        self.assertEqual(names({"field": win, "op": "is", "value": "Yes"}), ["NEW"])
        self.assertEqual(names({"field": badge, "op": "true"}), ["OLD"])
        self.assertEqual(names({"field": maint, "op": "empty"}), ["L-1", "NONE"])
        rows = reports.run({"source": "devices", "columns": ["hostname", maint], "sort": maint, "desc": True})[1]
        self.assertEqual(rows[0][maint], date(2025, 6, 1))


class SpiceworksCustomColumnTests(TestCase):
    def test_c_columns_become_custom_fields_with_a_kind_from_the_data(self):
        from tickets.management.commands.import_spiceworks import Command
        from collections import Counter
        from zoneinfo import ZoneInfo
        cmd = Command()
        cmd.tz, cmd.stats = ZoneInfo("America/New_York"), Counter()  # set by handle() in a real run
        rows = [
            {"c_purchase_order": "PO1", "c_win_eleven_capable": "yes", "c_last_maintenance_date": "2018-10-26",
             "c_office_connection_type": "VPN", "c_badge": "", "name": "A"},
            {"c_purchase_order": "", "c_win_eleven_capable": "MAYBE", "c_last_maintenance_date": "",
             "c_office_connection_type": "LOCAL LAN", "c_badge": "", "name": "B"},
        ]
        found = cmd.custom_columns(rows)
        self.assertEqual({col: (cf.name, cf.kind) for col, cf in found.items()}, {
            "c_win_eleven_capable": ("Windows 11 capable", CustomField.Kind.CHOICE),
            "c_last_maintenance_date": ("Last maintenance", CustomField.Kind.DATE),
            "c_office_connection_type": ("Connects to office via", CustomField.Kind.TEXT),
        })  # c_purchase_order has a column of its own; c_badge is always empty
        win, maint, via = (found[c].key for c in ("c_win_eleven_capable", "c_last_maintenance_date",
                                                  "c_office_connection_type"))
        self.assertEqual(cmd.custom_values(rows[0], found), {win: "Yes", maint: "2018-10-26", via: "VPN"})
        self.assertEqual(cmd.custom_values(rows[1], found), {win: "Maybe", via: "LOCAL LAN"})
        self.assertEqual(cmd.stats["unparsed timestamps"], 0)  # guessing kinds isn't a parse failure
