import tempfile
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from mail import outbound, processor
from mail.models import MailMessage, MailState
from tickets import services
from tickets.models import Ticket

from .test_processor import MAILBOX, FakeMailbox, msg

D = MailMessage.Decision
S = MailMessage.State


class SendingMailbox(FakeMailbox):
    def __init__(self, messages=()):
        super().__init__(messages)
        self.sent_mail = []
        self.recipients = []

    def send_reply(self, graph_id, to, text, subject):
        self.recipients.append(to)
        self.sent_mail.append(("reply", graph_id, text, subject))
        return {"id": f"draft-{len(self.sent_mail)}", "internetMessageId": f"<out{len(self.sent_mail)}@x>",
                "conversationId": "c-1"}

    def send_new(self, to, text, subject, **threading):
        self.sent_mail.append(("new", to, text, subject))
        return {"id": "draft-new", "internetMessageId": "<new@x>", "conversationId": "c-new"}


SETTINGS = dict(
    MAIL_MAILBOX=MAILBOX, MAIL_INTERNAL_DOMAIN="example.com", MAIL_DONE_FOLDER="Completed",
    MAIL_TICKET_MAIL="on_close", MAIL_TENANT="t", MAIL_CLIENT="c", MAIL_CLIENT_SECRET="test-secret",
    MEDIA_ROOT=tempfile.mkdtemp(), MAIL_STAFF_AUTH="lenient",  # test mail has no Exchange headers
)


@override_settings(MAIL_MODE="live", **SETTINGS)
class OutboundTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan", role=User.Role.TECH, display_name="Jordan Smith", first_name="Jordan")
        self.mailbox = SendingMailbox()
        first = msg("drew.lane@example.com", "VPN down", "help", conversation="c-1")
        self.record = processor.process(first, self.mailbox)
        self.ticket = self.record.ticket

    def reply(self, body="Rebooted the firewall, try now", internal=False):
        comment, _ = services.add_reply(self.ticket, self.jordan, body, internal=internal)
        return comment, outbound.email_comment(comment, self.mailbox)

    def test_reply_goes_into_the_users_thread_with_the_ticket_tag(self):
        comment, status = self.reply()
        kind, graph_id, text, subject = self.mailbox.sent_mail[0]
        self.assertEqual((kind, graph_id), ("reply", self.record.graph_id))
        self.assertEqual(subject, f"RE: [#{self.ticket.pk}] VPN down")
        self.assertIn("<p>Rebooted the firewall, try now</p>", text)
        self.assertIn("<p>Thanks,<br>Jordan</p>", text)  # the default sign-off
        self.assertEqual(status, "Emailed to drew.lane@example.com")
        comment.refresh_from_db()
        self.assertEqual(comment.email_status, status)

    def test_sent_items_capture_skips_our_own_send(self):
        self.reply()
        self.mailbox.sent = [msg(MAILBOX, f"RE: [#{self.ticket.pk}] VPN down", "Rebooted", conversation="c-1")]
        self.mailbox.sent[0]["internetMessageId"] = "<out1@x>"
        self.mailbox.messages = {}
        MailState.objects.create(pk=1, started_at=timezone.now() - timedelta(minutes=5))
        processor.poll(self.mailbox)
        self.assertEqual(self.ticket.comments.filter(body__contains="Rebooted").count(), 1)

    def test_reply_is_html_with_lines_and_escaping(self):
        self.reply("Two steps:\n1. Reboot\n2. Try <again>")
        text = self.mailbox.sent_mail[0][2]
        self.assertIn("<p>Two steps:<br>1. Reboot<br>2. Try &lt;again&gt;</p>", text)

    def test_own_signature_is_used(self):
        self.jordan.email_signature = "Cheers,\nJordan\n555-0123 x1247"
        self.jordan.save()
        self.reply()
        self.assertIn("<p>Cheers,<br>Jordan<br>555-0123 x1247</p>", self.mailbox.sent_mail[0][2])

    def test_reply_never_quotes_mail_attached_privately_from_triage(self):
        MailMessage.objects.create(
            internet_message_id="<private@x>", graph_id="graph-private", conversation_id="c-1",
            received_at=timezone.now() + timedelta(minutes=1), from_address="drew.lane@example.com",
            decision=D.REPLY, state=S.DONE, ticket=self.ticket, private=True)
        self.reply()
        self.assertEqual(self.mailbox.sent_mail[0][1], self.record.graph_id)

    def test_internal_notes_never_email(self):
        _, status = self.reply("check the firewall logs", internal=True)
        self.assertEqual((status, self.mailbox.sent_mail), ("", []))

    def test_phish_reply_goes_to_the_reporter(self):
        body = "Reporter: Sam Park <sam.park@example.com>\nDisposition: Phish"
        record = processor.process(msg("sam.park@example.com", "[Phish Alert] Payroll", body),
                                   self.mailbox)
        comment, _ = services.add_reply(record.ticket, self.jordan, "Thanks, it was phishing; blocked.")
        self.assertEqual(outbound.email_comment(comment, self.mailbox), "Emailed to sam.park@example.com")

    def test_web_ticket_gets_a_new_message(self):
        drew = User.objects.get(email="drew.lane@example.com")
        ticket = Ticket.objects.create(summary="New laptop", requester=drew)
        comment, _ = services.add_reply(ticket, self.jordan, "It's on your desk.")
        outbound.email_comment(comment, self.mailbox)
        self.assertEqual(self.mailbox.sent_mail[-1][:2], ("new", "drew.lane@example.com"))
        self.assertEqual(self.mailbox.sent_mail[-1][3], f"RE: [#{ticket.pk}] New laptop")

    def test_no_address_no_email(self):
        ticket = Ticket.objects.create(summary="Walk-up")
        comment, _ = services.add_reply(ticket, self.jordan, "Done")
        self.assertIn("no email address", outbound.email_comment(comment, self.mailbox))
        self.assertEqual(self.mailbox.sent_mail, [])

    @override_settings(MAIL_MODE="shadow", MAIL_LIVE_SENDERS=["jordan.smith@example.com"])
    def test_shadow_mode_only_emails_test_senders(self):
        _, status = self.reply()
        self.assertEqual(status, "Not emailed (shadow mode): would go to drew.lane@example.com")
        self.assertEqual(self.mailbox.sent_mail, [])

    @override_settings(MAIL_MODE="off")
    def test_off_means_off(self):
        self.assertEqual(self.reply()[1], "")

    def test_view_sends_and_survives_a_graph_failure(self):
        self.client.force_login(self.jordan)
        url = reverse("ticket_reply", args=[self.ticket.pk])
        with mock.patch("mail.outbound.Mailbox", return_value=self.mailbox):
            self.client.post(url, {"body": "On it", "action": "send", "internal_mode": "public"})
        self.assertEqual(len(self.mailbox.sent_mail), 1)

        broken = SendingMailbox()
        broken.send_reply = mock.Mock(side_effect=RuntimeError("Graph is down"))
        with mock.patch("mail.outbound.Mailbox", return_value=broken):
            response = self.client.post(url, {"body": "Second try", "action": "send", "internal_mode": "public"}, follow=True)
        self.assertContains(response, "Reply saved, but the email failed")
        self.assertEqual(self.ticket.comments.get(body="Second try").email_status, "Email failed")

        self.client.post(url, {"body": "user fixed it", "action": "close_quiet"})
        self.assertEqual(len(self.mailbox.sent_mail), 1)  # Close never emails

        # Internal is the default: no internal_mode (or anything but "public") never emails.
        self.client.post(url, {"body": "note to self", "action": "send"})
        self.client.post(url, {"body": "and close", "action": "close"})
        self.assertEqual(len(self.mailbox.sent_mail), 1)
        self.assertFalse(self.ticket.comments.get(body="note to self").is_public)
