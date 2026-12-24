import tempfile
from unittest import mock

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from tickets.models import Attachment, Comment, DeletedFile, Ticket


class RenameTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("jordan", role=User.Role.TECH))
        self.ticket = Ticket.objects.create(summary="Warning Email")

    def rename(self, value):
        self.client.post(reverse("ticket_update", args=[self.ticket.pk]), {"field": "summary", "value": value})
        self.ticket.refresh_from_db()

    def test_rename_records_the_old_title(self):
        self.rename("  DKIM not published   for example.org ")
        self.assertEqual(self.ticket.summary, "DKIM not published for example.org")
        event = self.ticket.comments.get(kind=Comment.Kind.EVENT)
        self.assertIn("Warning Email", event.body)

    def test_blank_or_unchanged_does_nothing(self):
        self.rename("   ")
        self.rename("Warning Email")
        self.assertEqual(self.ticket.summary, "Warning Email")
        self.assertFalse(self.ticket.comments.exists())


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class DeleteCommentTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan", role=User.Role.TECH)
        self.client.force_login(self.jordan)
        self.ticket = Ticket.objects.create(summary="Mailbox alias")

    def delete(self, comment, ticket=None):
        return self.client.post(reverse("comment_delete", args=[(ticket or self.ticket).pk, comment.pk]))

    def test_deletes_a_duplicate_note_and_its_files_and_leaves_a_history_line(self):
        note = Comment.objects.create(ticket=self.ticket, author=self.jordan, body="dup", is_public=False,
                                      kind=Comment.Kind.NOTE)
        attachment = Attachment(ticket=self.ticket, comment=note, filename="a.txt", size=1)
        attachment.file.save("a.txt", ContentFile(b"x"), save=True)
        self.delete(note)
        self.assertFalse(Comment.objects.filter(pk=note.pk).exists())
        self.assertFalse(Attachment.objects.filter(pk=attachment.pk).exists())
        self.assertTrue(DeletedFile.objects.filter(name=attachment.file.name).exists())
        event = self.ticket.comments.get()
        self.assertEqual(event.kind, Comment.Kind.EVENT)
        self.assertIn("internal note", event.body)

    def test_history_lines_stay(self):
        event = Comment.objects.create(ticket=self.ticket, body="Changed status", is_public=False,
                                       kind=Comment.Kind.EVENT)
        self.delete(event)
        self.assertTrue(Comment.objects.filter(pk=event.pk).exists())

    def test_comment_must_belong_to_the_ticket_in_the_url(self):
        other = Ticket.objects.create(summary="Other")
        note = Comment.objects.create(ticket=other, author=self.jordan, body="keep", kind=Comment.Kind.NOTE)
        self.assertEqual(self.delete(note).status_code, 404)
        self.assertTrue(Comment.objects.filter(pk=note.pk).exists())

    def test_get_does_not_delete(self):
        note = Comment.objects.create(ticket=self.ticket, author=self.jordan, body="keep", kind=Comment.Kind.NOTE)
        self.client.get(reverse("comment_delete", args=[self.ticket.pk, note.pk]))
        self.assertTrue(Comment.objects.filter(pk=note.pk).exists())


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class NoteAttachmentTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan", role=User.Role.TECH)
        self.client.force_login(self.jordan)
        self.ticket = Ticket.objects.create(summary="Phone system migration")

    def post(self, files, **data):
        from django.core.files.uploadedfile import SimpleUploadedFile
        uploads = [SimpleUploadedFile(name, content, content_type="application/pdf") for name, content in files]
        return self.client.post(reverse("ticket_reply", args=[self.ticket.pk]),
                                {"body": "", "internal_mode": "internal", "action": "send", "files": uploads, **data})

    def test_a_pdf_on_an_internal_note_with_no_text(self):
        self.post([("3CX quote.pdf", b"%PDF-1.4 quote")])
        note = self.ticket.comments.get()
        self.assertEqual((note.kind, note.is_public), (Comment.Kind.NOTE, False))
        attachment = note.attachments.get()
        self.assertEqual((attachment.filename, attachment.uploaded_by, attachment.size),
                         ("3CX quote.pdf", self.jordan, 14))
        self.assertEqual(self.client.get(reverse("attachment", args=[attachment.pk]))["Content-Type"],
                         "application/pdf")

    def test_files_on_an_email_reply_are_refused_and_nothing_is_sent(self):
        self.post([("quote.pdf", b"%PDF")], body="see attached", internal_mode="public")
        self.assertFalse(self.ticket.comments.exists())
        self.assertFalse(Attachment.objects.exists())

    def test_over_the_limit_saves_nothing(self):
        with mock.patch("tickets.services.MAX_UPLOAD_BYTES", 10):
            self.post([("big.pdf", b"x" * 11), ("ok.pdf", b"x")], body="two files")
        self.assertFalse(self.ticket.comments.exists())
        self.assertFalse(Attachment.objects.exists())

    def test_quiet_close_keeps_the_files_on_the_note(self):
        self.post([("final config.pdf", b"%PDF")], action="close_quiet")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, Ticket.Status.CLOSED)
        self.assertEqual(Attachment.objects.get().comment.kind, Comment.Kind.NOTE)
