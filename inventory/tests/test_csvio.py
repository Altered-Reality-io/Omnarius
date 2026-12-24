import io
from datetime import date
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from openpyxl import Workbook

from accounts.models import User
from inventory import assets, csvio
from inventory.models import AssetType, CustomField, Device, DeviceEvent, DeviceStatus, Site

E = DeviceEvent.Kind


def kind(name):
    return AssetType.objects.get(name=name)


class CsvTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.avery = User.objects.create_user("avery", display_name="Avery Quinn", email="avery@example.com")
        self.laptop = Device.objects.create(hostname="L-AVERY", serial_number="5CG111", asset_type=kind("Laptop"),
                                            primary_user=self.avery)
        self.dock = Device.objects.create(hostname="DOCK-1", serial_number="PLG-9", asset_type=kind("Dock"))
        assets.attach(self.dock, self.laptop)
        self.client.force_login(self.tech)

    def upload(self, text, name="assets.csv"):
        return self.client.post(reverse("device_import"), {"file": SimpleUploadedFile(name, text.encode())})

    def test_preview_saves_nothing_then_import_does_it(self):
        text = ("Serial Number,Name,Type,Status,Assigned to,Location,Purchase date,Price,Warranty\n"
                "5CG111,,,Deployed,,Remote,,,12/31/2027\n"
                "NEW-1,LCD-NEW,LCD,Ready to Deploy,avery@example.com,Office,3/4/2024,$189.99,\n")
        page = self.upload(text)
        self.assertEqual(page.context["summary"], {"new": 1, "update": 1, "same": 0, "skip": 0})
        self.assertEqual(Device.objects.count(), 2)  # preview only
        self.assertContains(page, "Import 2 rows")
        response = self.client.post(reverse("device_import"), {
            "draft": page.context["draft"].pk, "map": [k for _, k in page.context["columns"]], "action": "import"}, follow=True)
        self.assertContains(response, "Imported: 1 new, 1 updated.")
        self.laptop.refresh_from_db()
        self.assertEqual((self.laptop.status.name, self.laptop.site.name, self.laptop.warranty_expires),
                         ("Deployed", "Remote", date(2027, 12, 31)))
        self.assertEqual(self.laptop.primary_user, self.avery)  # blank cell = left alone
        new = Device.objects.get(serial_number="NEW-1")
        self.assertEqual((new.hostname, new.asset_type.name, new.primary_user, new.purchase_date, new.purchase_price),
                         ("LCD-NEW", "Monitor", self.avery, date(2024, 3, 4), Decimal("189.99")))
        self.assertEqual(list(new.events.values_list("kind", flat=True)), [E.ASSIGNED, E.ADDED])
        self.assertTrue(self.laptop.events.filter(kind=E.LOCATION, by=self.tech).exists())

    def test_problems_skip_the_row_only(self):
        text = ("Name,Serial,Status,Assigned to,Purchase date\n"
                "PC-A,S1,Bogus,,\n"
                "PC-B,S2,,Nobody Here,\n"
                "PC-C,S3,,,someday\n"
                "PC-D,S4,,,\n"
                "PC-E,S4,,,\n")
        rows = {r.name: r for r in csvio.plan(text)[2]}
        self.assertIn("No status called Bogus", rows["PC-A"].problems[0])
        self.assertEqual(rows["PC-B"].problems, ["No one called Nobody Here"])
        self.assertIn("isn't a date", rows["PC-C"].problems[0])
        self.assertEqual((rows["PC-D"].action, rows["PC-E"].problems), ("new", ["Same serial number as row 5"]))
        self.assertEqual(csvio.apply(text, None, self.tech)["new"], 1)
        self.assertEqual(Device.objects.filter(hostname__startswith="PC-").count(), 1)

    def test_export_then_import_is_a_round_trip(self):
        self.laptop.notes = "=HYPERLINK(\"http://evil\")"
        self.laptop.model = '14" EliteBook, "G8"'  # inch marks and commas
        self.laptop.save()
        response = self.client.get(reverse("device_export"), {"type": kind("Laptop").pk})
        text = response.content.decode("utf-8-sig")
        self.assertIn("'=HYPERLINK", text)  # Excel won't run it
        self.assertIn("Avery Quinn <avery@example.com>", text)
        self.assertNotIn("DOCK-1", text)  # filtered
        headers, mapping, rows, summary = csvio.plan(text)
        self.assertEqual(summary, {"new": 0, "update": 0, "same": 1, "skip": 0})
        self.assertEqual(mapping[:3], ["id", "hostname", "asset_type"])
        self.assertNotIn("os_name", mapping)  # export-only columns aren't read back

    def test_matching_by_id_then_serial_then_name(self):
        text = f"ID,Name,Serial\n{self.dock.pk},DOCK-RENAMED,\n,,5CG111\n,DOCK-RENAMED,\n"
        rows = csvio.plan(text)[2]
        self.assertEqual([r.device for r in rows], [self.dock, self.laptop, None])
        self.assertEqual(rows[0].changes, [("Name", "DOCK-1", "DOCK-RENAMED")])

    def test_new_types_and_locations_are_flagged_and_made(self):
        text = "Name,Type,Location\nLBL-1,Label Maker,Annex\n"
        row = csvio.plan(text)[2][0]
        self.assertEqual(row.notes, ["New type Label Maker", "New location Annex"])
        self.assertFalse(Site.objects.filter(name="Annex").exists())
        csvio.apply(text, None, self.tech)
        device = Device.objects.get(hostname="LBL-1")
        self.assertEqual((device.asset_type.name, device.site.name), ("Label Maker", "Annex"))

    def test_custom_fields_by_their_name(self):
        cf = CustomField.objects.create(name="Windows 11 capable", kind=CustomField.Kind.CHOICE, choices="Yes\nNo\nMaybe")
        cf.types.add(kind("Laptop"))
        text = "Serial,Windows 11 capable\n5CG111,maybe\nPLG-9,Yes\n"
        rows = csvio.plan(text)[2]
        self.assertEqual(rows[0].values[cf.key], "Maybe")
        self.assertIn("not used for Dock", rows[1].notes[0])
        csvio.apply(text, None, self.tech)
        self.laptop.refresh_from_db()
        self.assertEqual(self.laptop.custom, {cf.key: "Maybe"})

    def test_giving_a_laptop_and_its_dock_away_keeps_them_together(self):
        dana = User.objects.create_user("dana", display_name="Dana Pike", email="dana@example.com")
        text = "Name,Assigned to\nDOCK-1,dana@example.com\nL-AVERY,dana@example.com\n"  # dock first
        assigned = self.dock.events.filter(kind=E.ASSIGNED).count()
        csvio.apply(text, None, self.tech)
        self.dock.refresh_from_db()
        self.assertEqual((self.dock.primary_user, self.dock.attached_to), (dana, self.laptop))
        self.assertEqual(self.dock.events.filter(kind=E.ASSIGNED).count(), assigned + 1)
        self.assertFalse(self.dock.events.filter(kind=E.DETACHED).exists())

    def test_nan_and_infinity_are_not_numbers(self):
        cf = CustomField.objects.create(name="Ports", kind=CustomField.Kind.NUMBER)
        rows = csvio.plan("Name,Price,Ports\nX-1,NaN,1\nX-2,1,Infinity\nX-3,-inf,1\n")[2]
        self.assertEqual([r.action for r in rows], ["skip", "skip", "skip"])
        self.assertIn("isn't an amount", rows[0].problems[0])
        self.assertIn("isn't a number", rows[1].problems[0])

    def test_one_serial_for_two_existing_assets_is_refused(self):
        text = f"ID,Serial\n{self.laptop.pk},SN999\n{self.dock.pk},SN999\n"
        rows = csvio.plan(text)[2]
        self.assertEqual(rows[1].problems, ["Same serial number as row 2"])

    def test_mapping_can_be_changed(self):
        text = "Thing,Code\nPRN-1,ABC\n"
        self.assertEqual(csvio.plan(text)[1], ["", ""])
        row = csvio.plan(text, ["hostname", "asset_tag"])[2][0]
        self.assertEqual((row.action, row.values), ("new", {"hostname": "PRN-1", "asset_tag": "ABC"}))

    def test_xlsx_and_semicolons(self):
        wb = Workbook()
        wb.active.append(["Name", "Serial", "Purchase date"])
        wb.active.append(["X-1", "XS1", date(2025, 1, 2)])
        buf = io.BytesIO()
        wb.save(buf)
        page = self.client.post(reverse("device_import"), {"file": SimpleUploadedFile("a.xlsx", buf.getvalue())})
        self.assertEqual(page.context["rows"][0].values["purchase_date"], date(2025, 1, 2))
        self.assertEqual(csvio.plan("Name;Serial\nY-1;YS1\n")[2][0].values, {"hostname": "Y-1", "serial_number": "YS1"})

    def test_bulk_export_of_ticked_rows(self):
        response = self.client.post(reverse("device_bulk"), {"pick": [self.dock.pk], "action": "export"})
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        text = response.content.decode("utf-8-sig")
        self.assertIn("DOCK-1", text)
        self.assertIn("L-AVERY", text)  # as what the dock is attached to
        self.assertEqual(text.count("\n"), 2)

    def test_template_and_end_users(self):
        self.assertIn("Serial number", self.client.get(reverse("device_import"), {"template": 1}).content.decode())
        self.client.force_login(self.avery)
        self.assertEqual(self.client.get(reverse("device_export")).status_code, 403)
        self.assertEqual(self.client.post(reverse("device_import"), {"text": "Name\nX\n", "action": "import"}).status_code, 403)


class XlsxUnpackTests(SimpleTestCase):
    """Security review 2026-12-22: the unpacked size is measured, not taken from the zip."""

    def test_an_entry_that_lies_about_its_size(self):
        import struct
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("xl/sharedStrings.xml", b"\0" * (csvio.MAX_UNZIPPED + 10 * 1024 * 1024))
        raw = bytearray(buf.getvalue())
        # Rewrite the declared uncompressed size (local header and central directory) to 10.
        local = raw.find(b"PK\x03\x04")
        raw[local + 22:local + 26] = struct.pack("<I", 10)
        central = raw.find(b"PK\x01\x02")
        raw[central + 24:central + 28] = struct.pack("<I", 10)
        # zipfile itself stops at the declared size (the CRC then fails); measuring is a
        # second guard. Either way the file is refused, not unpacked.
        with self.assertRaises(csvio.FileError):
            csvio.xlsx_to_csv(bytes(raw))

    def test_an_honest_big_entry(self):
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("xl/sharedStrings.xml", b"\0" * (csvio.MAX_UNZIPPED + 1))
        with self.assertRaises(csvio.FileError) as caught:
            csvio.xlsx_to_csv(buf.getvalue())
        self.assertIn("too big once unpacked", str(caught.exception))
