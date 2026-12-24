"""Asset import: limits checked while a sheet is read, the preview kept on the server (so a
2 MB file isn't posted back), and the formula guard (review, Phase 1)."""
import io
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from accounts.models import User
from inventory import csvio
from inventory.models import Device, ImportDraft


def xlsx(rows):
    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class SheetLimitTests(SimpleTestCase):
    def test_too_many_rows(self):
        with self.assertRaisesMessage(csvio.FileError, "more than 5000 rows"):
            csvio.xlsx_to_csv(xlsx([["Name"]] + [[f"PC-{n}"] for n in range(csvio.MAX_ROWS + 1)]))
        self.assertEqual(csvio.xlsx_to_csv(xlsx([["Name"], ["PC-1"]])).split(), ["Name", "PC-1"])

    def test_too_many_columns(self):
        with self.assertRaisesMessage(csvio.FileError, "more than 200 columns"):
            csvio.xlsx_to_csv(xlsx([["Name"] + [f"c{n}" for n in range(csvio.MAX_COLUMNS)]]))
        with self.assertRaisesMessage(csvio.FileError, "more than 200 columns"):
            csvio.rows_of(",".join(["x"] * (csvio.MAX_COLUMNS + 1)) + "\n")

    def test_endless_blank_rows(self):
        book = Workbook()
        book.active.append(["Name"])
        book.active.cell(row=csvio.MAX_SHEET_ROWS + 10, column=1, value="far away")
        out = io.BytesIO()
        book.save(out)
        with self.assertRaisesMessage(csvio.FileError, "goes on past"):
            csvio.xlsx_to_csv(out.getvalue())

    def test_formula_guard(self):
        for text in ("=1+1", " =1+1", "  @SUM(A1)", "\n=1", "\t1", "-5", "+1"):
            with self.subTest(text=text):
                self.assertEqual(csvio.safe(text), "'" + text)
        for text in ("PC-1", "a = b", ""):
            self.assertEqual(csvio.safe(text), text)


class DraftTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech1", role=User.Role.TECH)
        self.client.force_login(self.tech)

    def upload(self, text):
        return self.client.post(reverse("device_import"), {"file": SimpleUploadedFile("a.csv", text.encode())})

    def test_preview_page_carries_only_an_id(self):
        big = "Name,Notes\n" + "".join(f"PC-{n},{'x' * 380}\n" for n in range(4500))  # about 1.7 MB
        page = self.upload(big)
        draft = page.context["draft"]
        self.assertNotIn('name="text"', page.content.decode())  # the file isn't in the form
        response = self.client.post(reverse("device_import"), {
            "draft": draft.pk, "map": ["hostname", "notes"], "action": "import"}, follow=True)
        self.assertContains(response, "Imported: 4500 new")
        self.assertFalse(ImportDraft.objects.exists())  # gone after import

    def test_someone_elses_or_an_old_draft_is_refused(self):
        draft = ImportDraft.objects.create(user=User.objects.create_user("tech2", role=User.Role.TECH), text="Name\nX\n")
        response = self.client.post(reverse("device_import"), {"draft": draft.pk, "action": "import"})
        self.assertContains(response, "That preview has expired")
        self.assertFalse(Device.objects.exists())
        mine = ImportDraft.objects.create(user=self.tech, text="Name\nX\n")
        ImportDraft.objects.filter(pk=mine.pk).update(created_at=timezone.now() - timedelta(days=2))
        self.assertContains(self.client.post(reverse("device_import"), {"draft": mine.pk, "action": "import"}),
                            "That preview has expired")

    def test_one_per_person(self):
        self.upload("Name\nA\n")
        self.upload("Name\nB\n")
        self.assertEqual(ImportDraft.objects.filter(user=self.tech).count(), 1)


class ImportReviewTests(TestCase):
    """From the agy + codex review of 9987d85."""

    def setUp(self):
        self.tech = User.objects.create_user("tech1", role=User.Role.TECH)
        self.client.force_login(self.tech)

    def test_columns_far_out_are_caught(self):
        book = Workbook()
        book.active.append(["Name"])
        book.active.cell(row=2, column=1, value="PC-1")
        book.active.cell(row=2, column=300, value="hidden")  # 201 is blank, 300 isn't
        out = io.BytesIO()
        book.save(out)
        with self.assertRaisesMessage(csvio.FileError, "more than 200 columns"):
            csvio.xlsx_to_csv(out.getvalue())

    def test_huge_once_unpacked(self):
        import zipfile
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("xl/sharedStrings.xml", "a" * (csvio.MAX_UNZIPPED + 1))
        self.assertLess(len(out.getvalue()), 1_000_000)
        with self.assertRaisesMessage(csvio.FileError, "too big once unpacked"):
            csvio.xlsx_to_csv(out.getvalue())

    def test_utf16_and_binary(self):
        text = "Name\nPC-1\n".encode("utf-16")
        page = self.client.post(reverse("device_import"), {"file": SimpleUploadedFile("a.csv", text)})
        self.assertEqual(page.context["summary"]["new"], 1)
        page = self.client.post(reverse("device_import"), {"file": SimpleUploadedFile("a.csv", b"Name\x00\x01\nX")})
        self.assertContains(page, "read that file as text")

    def test_import_twice_imports_once(self):
        page = self.client.post(reverse("device_import"), {"file": SimpleUploadedFile("a.csv", b"Name\nPC-NEW\n")})
        post = {"draft": page.context["draft"].pk, "map": ["hostname"], "action": "import"}
        self.client.post(reverse("device_import"), post)
        self.assertContains(self.client.post(reverse("device_import"), post), "That preview has expired")
        self.assertEqual(Device.objects.filter(hostname="PC-NEW").count(), 1)

    def test_old_drafts_cleared_by_the_hourly_job(self):
        from config.jobs import import_drafts
        old = ImportDraft.objects.create(user=self.tech, text="x")
        ImportDraft.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=2))
        ImportDraft.objects.create(user=self.tech, text="y")
        self.assertIn("1 old import", import_drafts())
        self.assertEqual(ImportDraft.objects.count(), 1)
