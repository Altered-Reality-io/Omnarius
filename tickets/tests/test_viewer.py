"""Attachments open in a popup on the ticket page; PDFs with active content are only offered
as a download (tickets/pdfcheck.py)."""
import io
import tempfile
import zlib

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from tickets.models import Attachment, Comment, Ticket
from tickets.pdfcheck import has_active_content

PLAIN = b"%PDF-1.4\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n%%EOF"


def pdf_with_stream(content):
    return b"%PDF-1.5\n4 0 obj << /Type /ObjStm /Filter /FlateDecode >>\nstream\n" + zlib.compress(content) + \
        b"\nendstream\nendobj\n%%EOF"


class PdfCheckTests(TestCase):
    def test_plain_pdf_is_fine(self):
        self.assertFalse(has_active_content(io.BytesIO(PLAIN)))
        self.assertFalse(has_active_content(io.BytesIO(pdf_with_stream(b"<< /Type /Page >> BT (hi) Tj ET"))))

    def test_active_content_is_found(self):
        for data in (
            b"%PDF-1.4 << /OpenAction << /S /JavaScript /JS (app.alert(1)) >> >>",
            b"%PDF-1.4 << /S /Launch /F (cmd.exe) >>",
            b"%PDF-1.4 << /Names << /EmbeddedFiles 3 0 R >> >>",
            b"%PDF-1.4 << /S /J#61vaScript >>",  # #xx-escaped name
            pdf_with_stream(b"<< /S /JavaScript /JS (x) >>"),  # hidden in a compressed object stream
        ):
            with self.subTest(data=data[:40]):
                self.assertTrue(has_active_content(io.BytesIO(data)))

    def test_review_2026_12_22_bypasses(self):
        import base64
        import zlib
        js = b"<< /S /JavaScript /JS (x) >>"
        for data in (
            b"%PDF-1.4\n5 0 obj << /Filter /FlateDecode >> stream \r\n" + zlib.compress(js) + b"\nendstream",  # space
            b"%PDF-1.4\n5 0 obj << /Filter /FlateDecode >> stream\r" + zlib.compress(js) + b"\nendstream",  # CR only
            b"%PDF-1.4\n5 0 obj << /Filter /ASCII85Decode >> stream\n" + base64.a85encode(js) + b"\nendstream",
            b"%PDF-1.4\n5 0 obj << /Filter [/ASCIIHexDecode /FlateDecode] >> stream\n"
            + zlib.compress(js).hex().encode() + b"\nendstream",
            b"%PDF-1.4\n5 0 obj << /Filter /FlateDecode >> stream\nnot really flate\nendstream",
            b"%PDF-1.4 << /OpenAction << /S /URI /URI (http://x) >> >>",
            b"%PDF-1.4 << /OpenAction 9 0 R >>",
            b"%PDF-1.4 << /AcroForm << /XFA 7 0 R >> >>",
            b"%PDF-1.4 << /S /GoToR /F (other.pdf) >>",
        ):
            with self.subTest(data=data[:60]):
                self.assertTrue(has_active_content(io.BytesIO(data)))

    def test_ordinary_pdfs_still_show(self):
        for data in (
            b"%PDF-1.4 << /OpenAction [3 0 R /Fit] >>",  # open at page 1
            b"%PDF-1.4\n6 0 obj << /Subtype /Image /Filter /DCTDecode /Length 4 >> stream\n\xff\xd8\xff\xe0\nendstream",
            b"%PDF-1.4\n6 0 obj << /Subtype /Image /Filter [/FlateDecode /DCTDecode] >> stream\n\x00\x01\nendstream",
        ):
            with self.subTest(data=data[:60]):
                self.assertFalse(has_active_content(io.BytesIO(data)))


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class ViewerTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))
        self.ticket = Ticket.objects.create(summary="x", description="d", source="web")

    def attach(self, filename, content_type, data):
        return Attachment.objects.create(ticket=self.ticket, file=ContentFile(data, name="f.bin"),
                                         filename=filename, content_type=content_type, size=len(data))

    def test_pdf_can_be_framed_by_our_pages_only(self):
        response = self.client.get(reverse("attachment", args=[self.attach("a.pdf", "application/pdf", PLAIN).pk]),
                                   {"preview": "1"})
        self.assertTrue(response["Content-Disposition"].startswith("inline"))
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(response["Content-Security-Policy"],
                         "default-src 'none'; object-src 'self'; frame-ancestors 'self'")

    def test_active_pdf_is_not_shown(self):
        bad = self.attach("bad.pdf", "application/pdf", b"%PDF-1.4 << /S /JavaScript /JS (x) >>")
        response = self.client.get(reverse("attachment", args=[bad.pk]), {"preview": "1"})
        self.assertContains(response, "isn't shown here")
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")
        download = self.client.get(reverse("attachment", args=[bad.pk]), {"download": "1"})
        self.assertTrue(download["Content-Disposition"].startswith("attachment"))
        self.assertEqual(download["Content-Type"], "application/octet-stream")

    def test_download_always_downloads(self):
        image = self.attach("a.png", "image/png", b"\x89PNG")
        response = self.client.get(reverse("attachment", args=[image.pk]), {"download": "1"})
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))

    def test_ticket_page_links(self):
        comment = Comment.objects.create(ticket=self.ticket, body="see attached")
        for name, kind in (("a.png", "image/png"), ("b.pdf", "application/pdf"), ("c.docx", "application/msword")):
            Attachment.objects.create(ticket=self.ticket, comment=comment, file=ContentFile(b"x", name="f.bin"),
                                      filename=name, content_type=kind, size=1)
        html = self.client.get(reverse("ticket", args=[self.ticket.pk])).content.decode()
        self.assertIn('data-preview="image" data-name="a.png"', html)
        self.assertIn('data-preview="pdf" data-name="b.pdf"', html)
        docx = html[html.index("c.docx") - 300:html.index("c.docx")]
        self.assertIn(" download>", docx)
        self.assertNotIn('target="_blank"', html[html.index('class="files"'):])


class PdfSecondPassTests(TestCase):
    """Second review pass 2026-12-22: comments, strings and padding can't hide a stream's filter."""

    JS = zlib.compress(b"1 0 2 0 << /OpenAction << /S /JavaScript /JS (void 0) >> >>")

    def objstm(self, dictionary):
        return (b"%PDF-1.5\n4 0 obj\n" + dictionary + b"\nstream\n" + self.JS + b"\nendstream\nendobj\n%%EOF")

    def test_bypasses(self):
        for data in (
            self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode /Note ( obj) >>"),
            self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode /Note (" + b"x" * 4100 + b") >>"),
            self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode /Length 49\n%  obj\n>>"),
            self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode " + b" " * 4100 + b">>"),
            self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode % /DCTDecode\n>>"),
            b"%PDF-1.5\n% stream\n" + self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode >>"),
            self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode /X << /Filter /DCTDecode >> >>"),
            self.objstm(b"<< /Type /ObjStm /Filter /DCTDecode /Filter /FlateDecode >>"),  # key twice
            self.objstm(b"<< /Type /ObjStm /Subtype /Image /Filter /FlateDecode >>"),
            self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode /DecodeParms << /Predictor 12 /Columns 5 >> >>"),
            self.objstm(b"<< /Type /ObjStm /Filter 9 0 R >>"),
            b"%PDF-1.5\n1 0 obj (unclosed\nendobj\n" + self.objstm(b"<< /Type /ObjStm /Filter /FlateDecode >>"),
            b"%PDF-1.5\n<< /Encrypt 5 0 R >>",
        ):
            with self.subTest(data=data[:90]):
                self.assertTrue(has_active_content(io.BytesIO(data)))

    def test_ordinary_streams(self):
        xref = (b"%PDF-1.5\n9 0 obj\n<< /Type /XRef /W [1 2 1] /Filter /FlateDecode /DecodeParms << /Columns 4 "
                b"/Predictor 12 >> >>\nstream\n" + zlib.compress(b"\x02\x01\x00\x10\x00") + b"\nendstream\nendobj\n")
        image = (b"5 0 obj\n<< /Subtype /Image /Filter /FlateDecode /DecodeParms << /Predictor 15 >> >>\nstream\n"
                 + zlib.compress(b"/JS ") + b"\nendstream\nendobj\n%%EOF")
        content = b"6 0 obj\n<< /Length 9 /Note (a ) string) >>\nstream\nBT ET q Q\nendstream\nendobj\n"
        self.assertFalse(has_active_content(io.BytesIO(xref + content + image)))
