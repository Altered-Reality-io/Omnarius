from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from tickets.models import Comment, Ticket


class QuietCloseTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan", role=User.Role.TECH)
        self.client.force_login(self.jordan)
        self.ticket = Ticket.objects.create(summary="3CX is down")

    def close(self, body=""):
        self.client.post(reverse("ticket_reply", args=[self.ticket.pk]), {"body": body, "action": "close_quiet"})
        self.ticket.refresh_from_db()

    def test_close_with_nothing_typed(self):
        self.close()
        self.assertEqual(self.ticket.status, Ticket.Status.CLOSED)
        self.assertFalse(self.ticket.comments.exclude(kind=Comment.Kind.EVENT).exists())

    def test_text_is_kept_as_internal_note(self):
        self.close("User rebooted, fixed")
        note = self.ticket.comments.exclude(kind=Comment.Kind.EVENT).get()
        self.assertEqual((note.kind, note.is_public, note.body), (Comment.Kind.NOTE, False, "User rebooted, fixed"))
        self.assertIsNone(self.ticket.first_response_at)  # a private note is not a response to the user
        self.assertEqual(self.ticket.status, Ticket.Status.CLOSED)

    def test_save_and_close_with_an_empty_note_just_closes(self):
        self.client.post(reverse("ticket_reply", args=[self.ticket.pk]),
                         {"body": "  ", "action": "close", "internal_mode": "internal"})
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, Ticket.Status.CLOSED)
        self.assertFalse(self.ticket.comments.exclude(kind=Comment.Kind.EVENT).exists())

    def test_email_and_close_with_nothing_typed_still_asks_for_text(self):
        self.client.post(reverse("ticket_reply", args=[self.ticket.pk]),
                         {"body": "", "action": "close", "internal_mode": "public"})
        self.ticket.refresh_from_db()
        self.assertNotEqual(self.ticket.status, Ticket.Status.CLOSED)


class DeleteTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan", role=User.Role.ADMIN)
        self.client.force_login(self.jordan)

    def test_delete_removes_ticket_and_files_but_keeps_subtickets(self):
        import tempfile

        from django.core.files.base import ContentFile
        from django.test import override_settings

        from tickets.models import Attachment

        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            parent = Ticket.objects.create(summary="Test ticket")
            child = Ticket.objects.create(summary="Child", parent=parent)
            Comment.objects.create(ticket=parent, body="hi")
            attachment = Attachment.objects.create(ticket=parent, file=ContentFile(b"x", name="a.txt"), filename="a.txt")
            storage, name = attachment.file.storage, attachment.file.name
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(reverse("ticket_delete", args=[parent.pk]))
            self.assertRedirects(response, reverse("queue"), fetch_redirect_response=False)
            self.assertFalse(Ticket.objects.filter(pk=parent.pk).exists())
            self.assertFalse(Comment.objects.filter(body="hi").exists())
            # The file waits for cleanup_media (run after the nightly backup), then goes.
            self.assertTrue(storage.exists(name))
            from django.core.management import call_command
            call_command("cleanup_media", stdout=__import__("io").StringIO())
            self.assertFalse(storage.exists(name))
            child.refresh_from_db()
            self.assertIsNone(child.parent)

    def test_delete_needs_post_and_a_tech(self):
        ticket = Ticket.objects.create(summary="Keep me")
        self.assertEqual(self.client.get(reverse("ticket_delete", args=[ticket.pk])).status_code, 405)
        self.client.force_login(User.objects.create_user("enduser"))
        self.assertEqual(self.client.post(reverse("ticket_delete", args=[ticket.pk])).status_code, 403)
        self.assertTrue(Ticket.objects.filter(pk=ticket.pk).exists())


class AttachmentDownloadTests(TestCase):
    def test_attachments_need_a_tech_login(self):
        import tempfile

        from django.core.files.base import ContentFile
        from django.test import override_settings

        from tickets.models import Attachment

        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            ticket = Ticket.objects.create(summary="Printer")
            shot = Attachment.objects.create(ticket=ticket, file=ContentFile(b"png", name="s.png"), filename="s.png",
                                             content_type="image/png")
            doc = Attachment.objects.create(ticket=ticket, file=ContentFile(b"x", name="r.xlsx"), filename="r.xlsx",
                                            content_type="application/vnd.ms-excel")
            url = reverse("attachment", args=[shot.pk])
            self.assertEqual(self.client.get(url).status_code, 302)  # to the login page
            self.client.force_login(User.objects.create_user("enduser"))
            self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_login(User.objects.create_user("jordan", role=User.Role.TECH))
            response = self.client.get(url)
            self.assertEqual(b"".join(response.streaming_content), b"png")
            self.assertTrue(response["Content-Disposition"].startswith("inline"))
            self.assertTrue(self.client.get(reverse("attachment", args=[doc.pk]))["Content-Disposition"]
                            .startswith("attachment"))
