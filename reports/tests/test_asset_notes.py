from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory.models import Device, DeviceNote
from reports.registry import REPORTS
from reports.templatetags.reports import cell


class AssetNotesReportTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", display_name="Riley", role=User.Role.TECH)
        self.client.force_login(self.tech)
        self.postage = Device.objects.create(hostname="POSTAGE01", notes="Postage Machine & Meter")
        DeviceNote.objects.create(device=self.postage, by=self.tech, spiceworks_id=611,
                                  text="Replaced the Ink cartridge.\nPart number IXINK357, $224.00")
        DeviceNote.objects.create(device=self.postage, by=self.tech, text="Ran 2 cleaning cycles")
        DeviceNote.objects.create(device=Device.objects.create(hostname="PRT01", retired=True),
                                  text="Ink cartridge low <again>")

    def rows(self, q=""):
        return REPORTS["asset-notes"].build({"q": q})

    def test_every_word_must_appear_in_notes_and_descriptions(self):
        self.assertEqual(len(self.rows()), 4)  # 3 notes + 1 description
        self.assertEqual({(r["hostname"], r["what"]) for r in self.rows("ink CARTRIDGE")},
                         {("POSTAGE01", "From Spiceworks"), ("PRT01", "Note")})
        self.assertEqual([r["what"] for r in self.rows("postage meter")], ["About this asset"])
        self.assertEqual(self.rows("ink cleaning"), [])
        self.assertIn("retired", self.rows("again")[0]["type"])

    def test_highlight_stays_out_of_tags_and_entities(self):
        col = REPORTS["asset-notes"].columns[-1]
        [row] = self.rows("again")
        self.assertEqual(cell(row, col), "Ink cartridge low &lt;<mark>again</mark>&gt;")
        row = {**self.rows("ixink357")[0], "highlight": ["br", "amp", "ixink357"]}
        html = cell(row, col)
        self.assertIn("<br>", html)
        self.assertIn("<mark>IXINK357</mark>", html)
        [about] = self.rows("postage")
        self.assertIn("&amp;", cell({**about, "highlight": ["amp"]}, col))

    def test_page_and_exports(self):
        url = reverse("report", args=["asset-notes"])
        page = self.client.get(url, {"q": "ixink357"})
        self.assertContains(page, "<mark>IXINK357</mark>", html=False)
        self.assertContains(page, 'value="ixink357"')
        self.assertNotContains(page, "Ran 2 cleaning cycles")
        xlsx = self.client.get(url, {"q": "ixink357", "format": "xlsx"})
        self.assertEqual(xlsx.status_code, 200)
        pdf = self.client.get(url, {"q": "ixink357", "format": "pdf"})
        self.assertEqual(pdf.status_code, 200)
        self.assertContains(self.client.get(reverse("reports")), "Asset notes")
