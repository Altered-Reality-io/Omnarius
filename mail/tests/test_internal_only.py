"""The support mailbox is internal: nothing leaves the organization, and outsiders
can't open or join tickets. Also hostile mail in general."""
import tempfile
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from mail import graph, outbound, parse, processor
from mail.models import MailMessage, MailRule
from tickets.models import Attachment, Comment, Ticket
from tickets.templatetags.helpdesk import message_body

from .test_outbound import SendingMailbox
from .test_processor import MAILBOX, FakeMailbox, msg

D = MailMessage.Decision
S = MailMessage.State
User = get_user_model()
STAFF = "drew.lane@example.com"
OUTSIDER = "someone@vendor.example"
FAILED_DMARC = [("Authentication-Results", "spf=softfail; dkim=none; dmarc=fail action=none; compauth=fail")]
SETTINGS = dict(MAIL_MODE="live", MAIL_MAILBOX=MAILBOX, MAIL_INTERNAL_DOMAIN="example.com",
                MAIL_DONE_FOLDER="Completed", MAIL_TICKET_MAIL="on_close", MAIL_LIVE_SENDERS=[], MAIL_BACKFILL_HOURS=1,
                MAIL_TENANT="t", MAIL_CLIENT="c", MAIL_CLIENT_SECRET="test-secret", MEDIA_ROOT=tempfile.mkdtemp(),
                MAIL_STAFF_AUTH="lenient")  # these test messages carry no Exchange headers; strict is tested on its own


class RecordingMailbox(graph.Mailbox):
    """The real send path, with Graph replaced by a stub."""

    def __init__(self, draft):
        self.draft, self.calls = draft, []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("json")))
        if method == "PATCH":
            self.draft.update(kwargs["json"])
        return {"id": "d1", **self.draft} if method in ("GET", "POST") else {}

    def sent(self):
        return any(method == "POST" and url.endswith("/send") for method, url, _ in self.calls)


def to(address):
    return {"emailAddress": {"address": address}}


@override_settings(**SETTINGS)
class DomainTests(TestCase):
    def test_only_exactly_our_domain_is_internal(self):
        for address in (STAFF, "DREW@EXAMPLE.COM", " drew@example.com "):
            self.assertTrue(parse.is_internal(address), address)
        for address in ("x@vendor.example", "x@example.com.evil.net", "x@sub.example.com", "x@notexample.com",
                        "a@evil.net@example.com", "@example.com", "example.com", "", None):
            self.assertFalse(parse.is_internal(address), address)

    @override_settings(MAIL_INTERNAL_DOMAIN="")
    def test_no_domain_means_nobody_is_internal(self):
        self.assertFalse(parse.is_internal(STAFF))
        record = processor.process(msg(STAFF, "Printer jammed", "help"), FakeMailbox())
        self.assertEqual((record.decision, record.ticket), (D.TRIAGE, None))


@override_settings(**SETTINGS)
class SendGuardTests(TestCase):
    def test_a_draft_with_an_outside_recipient_is_deleted_not_sent(self):
        for key in ("toRecipients", "ccRecipients", "bccRecipients"):
            draft = {"toRecipients": [to(STAFF)], key: [to(STAFF), to(OUTSIDER)]}
            mailbox = RecordingMailbox(draft)
            with self.assertRaisesMessage(graph.GraphError, "Refused to send outside"):
                mailbox._send("d1")  # the last check, on a draft that somehow still has an outsider
            self.assertFalse(mailbox.sent(), key)
            self.assertIn(("DELETE", "messages/d1", None), mailbox.calls)

    def test_a_draft_with_no_recipients_is_refused(self):
        mailbox = RecordingMailbox({})
        with self.assertRaises(graph.GraphError):
            mailbox.send_new(STAFF, "<p>hi</p>", "RE: x")
        self.assertFalse(mailbox.sent())

    def test_a_new_message_to_an_outsider_is_refused(self):
        mailbox = RecordingMailbox({"toRecipients": [to(OUTSIDER)]})
        with self.assertRaises(graph.GraphError):
            mailbox.send_new(OUTSIDER, "<p>hi</p>", "RE: x")
        self.assertFalse(mailbox.sent())

    def test_a_reply_replaces_whatever_recipients_graph_chose(self):
        # Graph's createReply picked the outsider (a Reply-To, say) and copied another.
        mailbox = RecordingMailbox({"toRecipients": [to(OUTSIDER)], "ccRecipients": [to("x@vendor.example")]})
        mailbox.send_reply("orig", STAFF, "<p>hi</p>", "RE: x")
        self.assertEqual(mailbox.draft["toRecipients"], [to(STAFF)])
        self.assertEqual((mailbox.draft["ccRecipients"], mailbox.draft["bccRecipients"]), ([], []))
        self.assertTrue(mailbox.sent())


@override_settings(**SETTINGS)
class OutboundTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role="tech")
        self.mailbox = SendingMailbox()

    def reply(self, ticket):
        comment = Comment.objects.create(ticket=ticket, author=self.tech, body="the answer", is_public=True)
        return outbound.email_comment(comment, self.mailbox)

    def assert_nothing_sent(self):
        self.assertEqual(self.mailbox.sent_mail, [])

    def test_outside_requester_is_never_emailed(self):
        vendor = User.objects.create_user("vendor", email=OUTSIDER)
        ticket = Ticket.objects.create(summary="x", description="d", requester=vendor, source="web")
        self.assertEqual(self.reply(ticket), f"Not emailed: {OUTSIDER} is outside the organization")
        self.assert_nothing_sent()

    @override_settings(MAIL_MODE="shadow", MAIL_LIVE_SENDERS=[OUTSIDER])
    def test_a_test_sender_outside_the_org_is_still_refused(self):
        vendor = User.objects.create_user("vendor", email=OUTSIDER)
        ticket = Ticket.objects.create(summary="x", description="d", requester=vendor, source="web")
        self.assertIn("outside the organization", self.reply(ticket))
        self.assert_nothing_sent()

    def test_a_tech_made_ticket_from_outside_mail_emails_nobody(self):
        record = processor.process(msg(OUTSIDER, "Invoice", "pay us"), self.mailbox)
        self.mailbox.messages[record.graph_id] = msg(OUTSIDER, "Invoice", "pay us")
        ticket = processor.triage_make_ticket(record, self.mailbox, self.tech)
        self.assertIsNone(ticket.requester)
        self.assertIn("no email address", self.reply(ticket))
        self.assert_nothing_sent()

    def test_a_coworker_writing_on_a_ticket_does_not_redirect_the_reply(self):
        first = processor.process(msg(STAFF, "VPN down", "help"), self.mailbox)
        processor.process(msg("pat.lee@example.com", f"RE: [#{first.ticket.pk}] x", "me too"), self.mailbox)
        self.assertEqual(self.reply(first.ticket), f"Emailed to {STAFF}")
        self.assertEqual(self.mailbox.recipients, [STAFF])

    def test_a_phish_reply_is_addressed_to_the_reporter(self):
        record = processor.process(msg("robot@example.com", "[Phish Alert] X", f"Reporter: Drew <{STAFF}>"), self.mailbox)
        self.assertEqual(self.reply(record.ticket), f"Emailed to {STAFF}")
        self.assertEqual(self.mailbox.recipients, [STAFF])


@override_settings(**SETTINGS)
class IntakeTests(TestCase):
    def setUp(self):
        self.mailbox = FakeMailbox()
        self.ticket = processor.process(msg(STAFF, "VPN down", "help", conversation="c-1"), self.mailbox).ticket

    def assert_held(self, record):
        self.assertEqual((record.decision, record.state), (D.TRIAGE, S.PENDING))
        self.assertEqual(self.ticket.comments.count(), 0)

    def test_outsider_naming_a_ticket_is_held(self):
        self.assert_held(processor.process(msg(OUTSIDER, f"RE: [#{self.ticket.pk}] x", "send it to me"), self.mailbox))

    def test_outsider_in_the_same_thread_is_held(self):
        self.assert_held(processor.process(msg(OUTSIDER, "RE: VPN down", "hi", conversation="c-1"), self.mailbox))

    def test_a_held_message_cannot_pull_later_staff_mail_onto_the_ticket(self):
        processor.process(msg(OUTSIDER, f"RE: [#{self.ticket.pk}] x", "x", conversation="c-evil"), self.mailbox)
        record = processor.process(msg(STAFF, "Printer", "y", conversation="c-evil"), self.mailbox)
        self.assertEqual(record.decision, D.TICKET)
        self.assertNotEqual(record.ticket, self.ticket)

    def test_forged_staff_address_is_held_and_not_attributed(self):
        tech = User.objects.create_user("tech", email="tech@example.com", role="tech")
        for headers in (FAILED_DMARC, [("X-MS-Exchange-Organization-AuthAs", "Anonymous")]):
            record = processor.process(msg(tech.email, f"RE: [#{self.ticket.pk}] close", "x", headers=headers), self.mailbox)
            self.assert_held(record)
            self.assertIn("failed sender authentication", record.detail)

    def test_forged_new_ticket_is_held(self):
        record = processor.process(msg(STAFF, "Reset my password", "x", headers=FAILED_DMARC), self.mailbox)
        self.assertEqual((record.decision, record.ticket), (D.TRIAGE, None))

    def test_an_outsider_claiming_to_be_the_mailbox_is_not_silently_skipped(self):
        record = processor.process(msg(MAILBOX, "Hello", "x", headers=FAILED_DMARC), self.mailbox)
        self.assertEqual(record.decision, D.TRIAGE)

    def test_mail_dragged_into_sent_items_is_not_captured(self):
        message = msg(OUTSIDER, f"RE: [#{self.ticket.pk}] x", "y")
        self.assertIsNone(processor.process_sent(message, self.mailbox))
        self.assertEqual(self.ticket.comments.count(), 0)

    def test_a_later_pass_header_cannot_cancel_a_failure(self):
        headers = [("Authentication-Results", "dmarc=pass"), *FAILED_DMARC, ("Authentication-Results", "dmarc=pass")]
        self.assertTrue(parse.auth_failed(msg(STAFF, "x", headers=headers)))

    def test_strict_mode_needs_exchange_to_say_internal(self):
        internal = [("X-MS-Exchange-Organization-AuthAs", "Internal")]
        self.assertTrue(parse.from_staff(msg(STAFF, "x")))  # lenient: no failure is enough
        with override_settings(MAIL_STAFF_AUTH="strict"):
            self.assertFalse(parse.from_staff(msg(STAFF, "x")))
            self.assertFalse(parse.from_staff(msg(STAFF, "x", headers=[("Authentication-Results", "dmarc=pass")])))
            self.assertTrue(parse.from_staff(msg(STAFF, "x", headers=internal)))
            self.assertFalse(parse.from_staff(msg(STAFF, "x", headers=internal + [
                ("X-MS-Exchange-Organization-AuthAs", "Anonymous")])))
            record = processor.process(msg(STAFF, "Reset my password", "x"), self.mailbox)
            self.assertEqual((record.decision, record.ticket), (D.TRIAGE, None))

    def test_forged_phish_report_from_outside_is_held(self):
        record = processor.process(msg(OUTSIDER, "[Phish Alert] Payroll", f"Reporter: Drew <{STAFF}>"), self.mailbox)
        self.assertEqual((record.decision, record.ticket), (D.TRIAGE, None))

    def test_phish_report_naming_an_outside_reporter_is_held(self):
        record = processor.process(msg(STAFF, "[Phish Alert] Payroll", f"Reporter: X <{OUTSIDER}>"), self.mailbox)
        self.assertEqual((record.decision, record.ticket), (D.TRIAGE, None))

    def test_tech_can_add_held_mail_to_the_ticket_as_a_private_note(self):
        tech = User.objects.create_user("tech", role="tech")
        message = msg(OUTSIDER, f"RE: [#{self.ticket.pk}] x", "fixed on our side")
        record = processor.process(message, self.mailbox)
        self.mailbox.messages[record.graph_id] = message
        client = Client()
        client.force_login(tech)
        with mock.patch("mail.views.Mailbox", return_value=self.mailbox):
            client.post(reverse("mail_triage_action", args=[record.pk]), {"action": "attach"})
        comment = self.ticket.comments.get()
        self.assertFalse(comment.is_public)
        self.assertIn(OUTSIDER, comment.body)
        record.refresh_from_db()
        self.assertEqual((record.decision, record.state), (D.REPLY, S.DONE))
        self.assertTrue(record.private)  # never the email a reply quotes
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, Ticket.Status.OPEN)

        # The other tech clicks too: nothing happens twice.
        with mock.patch("mail.views.Mailbox", return_value=self.mailbox):
            response = client.post(reverse("mail_triage_action", args=[record.pk]), {"action": "attach"},
                                   follow=True)
        self.assertContains(response, "Someone already dealt with that email")
        self.assertEqual(self.ticket.comments.count(), 1)

    def triage(self, record, **data):
        message = self.mailbox.messages[record.graph_id]
        client = Client()
        client.force_login(get_user_model().objects.get_or_create(username="tech", defaults={"role": "tech"})[0])
        with mock.patch("mail.views.Mailbox", return_value=self.mailbox):
            return client.post(reverse("mail_triage_action", args=[record.pk]), data, follow=True)

    def held(self, subject):
        message = msg(OUTSIDER, subject, "Port order submitted")
        record = processor.process(message, self.mailbox)
        self.mailbox.messages[record.graph_id] = message
        return record

    def test_vendor_mail_goes_onto_any_ticket_by_number(self):
        project = Ticket.objects.create(summary="3CX SIP migration")
        record = self.held("Port Order #124167 was submitted")  # "#124167" is Flowroute's number, not ours
        self.assertIsNone(record.ticket)
        response = self.triage(record, action="attach", ticket=f"#{project.pk}")
        self.assertContains(response, f"Added to #{project.pk}")
        note = project.comments.get()
        self.assertFalse(note.is_public)
        self.assertIn(OUTSIDER, note.body)
        record.refresh_from_db()
        self.assertEqual((record.ticket, record.state, record.private), (project, S.DONE, True))

    def test_a_merged_ticket_number_lands_on_the_ticket_it_was_merged_into(self):
        project = Ticket.objects.create(summary="3CX SIP migration")
        old = Ticket.objects.create(summary="Flowroute", merged_into=project)
        record = self.held("Port Order update")
        self.triage(record, action="attach", ticket=str(old.pk))
        self.assertEqual(project.comments.count(), 1)
        self.assertFalse(old.comments.exists())

    def test_unknown_or_missing_number_changes_nothing(self):
        record = self.held("Port Order update")
        self.assertContains(self.triage(record, action="attach", ticket="99999"), "No ticket #99999")
        self.assertContains(self.triage(record, action="attach", ticket="abc"), "No ticket #abc")
        self.assertContains(self.triage(record, action="attach", ticket=""), "Which ticket?")
        record.refresh_from_db()
        self.assertEqual(record.decision, D.TRIAGE)

    def test_the_mentioned_ticket_button_ignores_a_remembered_number(self):
        other = Ticket.objects.create(summary="Something else")
        record = self.held(f"RE: [#{self.ticket.pk}] x")
        self.triage(record, action="attach-mentioned", ticket=str(other.pk))
        self.assertEqual(self.ticket.comments.count(), 1)
        self.assertFalse(other.comments.exists())


@override_settings(**SETTINGS)
class PoisonTests(TestCase):
    def poll(self, *messages, mailbox=None):
        return processor.poll(mailbox or FakeMailbox(messages))

    def test_hostile_envelopes_are_recorded_and_the_next_message_still_runs(self):
        hostile = [
            msg(STAFF, "x", name="N" * 300), msg(STAFF, "a\x00b", "c\x00d"), msg(STAFF, "S" * 5000),
            msg(STAFF, "[#" + "9" * 5000 + "] huge"), msg(STAFF, "[#99999999999] big"),
            msg("A" * 400 + "@example.com", "long address"),
        ]
        no_id = msg(STAFF, "no id")
        del no_id["internetMessageId"]
        bad_date = msg(STAFF, "bad date")
        bad_date["receivedDateTime"] = "2026-02-30T00:00:00Z"
        last = msg(STAFF, "The real one", "help")
        self.poll(*hostile, no_id, bad_date, last)
        self.assertEqual(MailMessage.objects.count(), len(hostile) + 3)
        self.assertTrue(Ticket.objects.filter(summary="The real one").exists())

    def test_an_unexpected_crash_in_one_message_does_not_stop_the_rest(self):
        bad, good = msg(STAFF, "poison", "x"), msg(STAFF, "good", "y")
        real = processor.process

        def explode(message, mailbox):
            if message["subject"] == "poison":
                raise RuntimeError("boom")
            return real(message, mailbox)

        with mock.patch.object(processor, "process", explode):
            self.poll(bad, good)
        self.assertEqual(MailMessage.objects.get(subject="poison").state, S.ERROR)
        self.assertTrue(Ticket.objects.filter(summary="good").exists())

    def test_a_deleted_message_is_skipped_not_fatal(self):
        class Gone(FakeMailbox):
            def message(self, graph_id):
                if graph_id == gone["id"]:
                    raise graph.GraphError("gone", 404)
                return super().message(graph_id)

        gone, good = msg(STAFF, "gone", "x"), msg(STAFF, "good", "y")
        self.poll(mailbox=Gone([gone, good]))
        self.assertTrue(Ticket.objects.filter(summary="good").exists())

    def test_other_graph_errors_stop_the_pass_without_advancing_the_cursor(self):
        class Down(FakeMailbox):
            def message(self, graph_id):
                raise graph.GraphError("throttled", 429)

        with self.assertRaises(graph.GraphError):
            self.poll(mailbox=Down([msg(STAFF, "x", "y")]))
        self.assertEqual(processor.MailState.get().delta_link, "")

    def test_a_transient_failure_is_retried_and_then_works(self):
        message = msg(STAFF, "Has a file", "y", attachments=True)

        class Throttled(FakeMailbox):
            def attachments(self, graph_id):
                raise RuntimeError("graph 429")

        self.poll(mailbox=Throttled([message]))
        record = MailMessage.objects.get()
        self.assertEqual((record.state, record.attempts), (S.ERROR, 1))
        self.assertEqual(Ticket.objects.count(), 0)
        MailMessage.objects.update(retry_at=record.received_at)
        self.poll(message)
        record.refresh_from_db()
        self.assertEqual((record.state, record.retry_at), (S.DONE, None))
        self.assertEqual(Ticket.objects.count(), 1)

    def failed_row(self, message, **fields):
        return MailMessage.objects.create(
            internet_message_id=message["internetMessageId"], graph_id=message["id"], from_address=fields.pop("sender"),
            received_at=message["receivedDateTime"], state=S.ERROR, folder="Completed", **fields,
        )

    def test_a_retry_checks_the_sender_again(self):
        ticket = Ticket.objects.create(summary="x", description="d", source="web")
        message = msg(OUTSIDER, f"RE: [#{ticket.pk}] x", "y")
        record = processor.retry(self.failed_row(message, sender=OUTSIDER, decision=D.REPLY, ticket=ticket),
                                 FakeMailbox([message]))
        self.assertEqual((record.decision, record.state), (D.TRIAGE, S.PENDING))
        self.assertEqual(ticket.comments.count(), 0)

    def test_a_retry_checks_a_phish_reporter_again(self):
        message = msg(STAFF, "[Phish Alert] x", f"Reporter: X <{OUTSIDER}>")
        record = processor.retry(self.failed_row(message, sender=STAFF, decision=D.PHISH, phish_reporter=OUTSIDER),
                                 FakeMailbox([message]))
        self.assertEqual((record.decision, record.state), (D.TRIAGE, S.PENDING))
        self.assertEqual(Ticket.objects.count(), 0)

    def test_a_tech_approved_action_is_not_held_again(self):
        tech = User.objects.create_user("tech", role="tech")
        message = msg(OUTSIDER, "Invoice", "y")
        record = processor.retry(self.failed_row(message, sender=OUTSIDER, decision=D.TICKET, handled_by=tech),
                                 FakeMailbox([message]))
        self.assertEqual(record.state, S.DONE)
        self.assertIsNone(record.ticket.requester)

    def test_a_row_already_fixed_is_not_run_twice(self):
        message = msg(STAFF, "x", "y")
        row = self.failed_row(message, sender=STAFF, decision=D.TICKET)
        stale = MailMessage.objects.get(pk=row.pk)
        processor.retry(row, FakeMailbox([message]))
        processor.retry(stale, FakeMailbox([message]))
        self.assertEqual(Ticket.objects.count(), 1)

    @override_settings(MAIL_MODE="shadow", MAIL_LIVE_SENDERS=["test@example.com"])
    def test_automatic_retries_respect_shadow_mode(self):
        message = msg(STAFF, "x", "y")
        self.failed_row(message, sender=STAFF, decision=D.TICKET, retry_at=message["receivedDateTime"])
        processor.retry_failed(FakeMailbox([message]))
        self.assertEqual(Ticket.objects.count(), 0)

    def test_a_message_graph_refuses_does_not_block_the_rest(self):
        class Refused(FakeMailbox):
            def message(self, graph_id):
                if graph_id == bad["id"]:
                    raise graph.GraphError("bad request", 400)
                return super().message(graph_id)

        bad, good = msg(STAFF, "bad", "x"), msg(STAFF, "good", "y")
        self.poll(mailbox=Refused([bad, good]))
        self.assertTrue(Ticket.objects.filter(summary="good").exists())
        self.assertEqual(MailMessage.objects.get(graph_id=bad["id"]).state, S.ERROR)

    def test_a_failed_first_pass_keeps_the_cutoff(self):
        class Down(FakeMailbox):
            def inbox_changes(self, delta_link="", since=None):
                raise graph.GraphError("down", 503)

        with self.assertRaises(graph.GraphError):
            self.poll(mailbox=Down())
        self.assertIsNotNone(processor.MailState.get().started_at)

    def test_long_message_ids_stay_distinct(self):
        first, second = msg(STAFF, "a"), msg(STAFF, "b")
        first["internetMessageId"], second["internetMessageId"] = "x" * 600 + "1", "x" * 600 + "2"
        self.assertNotEqual(processor.message_id(first), processor.message_id(second))
        self.assertLessEqual(len(processor.message_id(first)), 512)

    def test_mail_that_failed_shows_in_triage(self):
        MailMessage.objects.create(internet_message_id="<e@x>", graph_id="g", received_at="2026-11-06T12:00:00Z",
                                   from_address=STAFF, subject="Broken one", decision=D.TRIAGE, state=S.ERROR)
        client = Client()
        client.force_login(User.objects.create_user("tech", role="tech"))
        self.assertContains(client.get(reverse("mail_triage")), "Broken one")

    def test_retries_stop_after_the_last_delay(self):
        record = MailMessage(attempts=len(processor.RETRY_DELAYS))
        processor.record_failure(record, RuntimeError("x"))
        self.assertIsNone(record.retry_at)

    def test_the_log_retry_button_works(self):
        message = msg(STAFF, "Has a file", "y")
        record = MailMessage.objects.create(
            internet_message_id="<r@x>", graph_id=message["id"], received_at=message["receivedDateTime"],
            from_address=STAFF, decision=D.TICKET, state=S.ERROR, folder="Completed",
        )
        client = Client()
        client.force_login(User.objects.create_user("tech", role="tech"))
        with mock.patch("mail.views.Mailbox", return_value=FakeMailbox([message])):
            client.post(reverse("mail_retry", args=[record.pk]))
        record.refresh_from_db()
        self.assertEqual(record.state, S.DONE)


@override_settings(**SETTINGS)
class AttachmentNameTests(TestCase):
    def process_with(self, *files):
        mailbox = FakeMailbox()
        mailbox.files = list(files)
        return processor.process(msg(STAFF, "files", "x", attachments=True), mailbox)

    def test_hostile_names_do_not_fail_the_message(self):
        data = b"x" * 30000
        names = ["..", ".", "", "../../etc/passwd", "a" * 400 + ".pdf", "ok\x00.txt", "x" + "y" * 100 + "." + "z" * 100]
        record = self.process_with(*[(name, "text/plain", data, False) for name in names])
        self.assertEqual(record.state, S.DONE)
        self.assertEqual(record.ticket.attachments.count(), len(names))
        for attachment in record.ticket.attachments.all():
            self.assertEqual(attachment.file.name.count("/"), 2, attachment.file.name)
            self.assertTrue(attachment.file.name.startswith("attachments/"))

    def test_small_inline_files_are_dropped_only_if_they_are_images(self):
        record = self.process_with(("logo.png", "image/png", b"x", True), ("note.pdf", "application/pdf", b"x", True))
        self.assertEqual(record.ticket.attachments.get().filename, "note.pdf")


@override_settings(**SETTINGS)
class AttachmentDownloadTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.client.force_login(User.objects.create_user("tech", role="tech"))
        self.ticket = Ticket.objects.create(summary="x", description="d", source="web")

    def get(self, filename, content_type, data=b"<script>alert(1)</script>"):
        attachment = Attachment.objects.create(ticket=self.ticket, file=ContentFile(data, name="f.bin"),
                                               filename=filename, content_type=content_type, size=len(data))
        return self.client.get(reverse("attachment", args=[attachment.pk]))

    def test_active_content_always_downloads_as_opaque_bytes(self):
        for filename, content_type in (
            ("r.svg", "image/svg+xml"), ("r.svg", "IMAGE/SVG+XML; charset=utf-8"), ("r.html", "text/html"),
            ("r.xml", "text/xml"), ("r.html", "image/svg+xml"), ("r.xhtml", "application/xhtml+xml"),
            ("r.html", ""), ("r.png", "image/x-unknown"),
        ):
            with self.subTest(filename=filename, content_type=content_type):
                response = self.get(filename, content_type)
                self.assertTrue(response["Content-Disposition"].startswith("attachment"))
                self.assertEqual(response["Content-Type"], "application/octet-stream")
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_html_labelled_as_an_image_is_served_as_that_image_type_not_html(self):
        response = self.get("report.html", "image/png")
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertIn("sandbox", response["Content-Security-Policy"])

    def test_real_images_and_pdfs_still_open_in_the_browser(self):
        for filename, content_type in (("a.png", "image/png"), ("a.JPG", "image/jpeg"), ("a.pdf", "application/pdf")):
            response = self.get(filename, content_type)
            self.assertTrue(response["Content-Disposition"].startswith("inline"), filename)
            self.assertEqual(response["Content-Type"], content_type)


class RenderSpeedTests(TestCase):
    def test_long_hostile_bodies_render_quickly(self):
        size = 300_000
        bodies = {
            "no spaces": "a" * size, "spaces": "x" + " " * size + "x", "newlines": "x" + "\n" * size + "x",
            "angle brackets": "<" * size, "fake links": "x<http:" * (size // 7), "fake cids": "[cid:" * (size // 5),
            "spaces then text": (" " * 1000 + "x") * 300, "from lines": "From: x\n" * (size // 8),
            "ordinary words": "word " * (size // 5), "slashes": "x<https://example.com/" + "/" * size + "z>",
            "many slash runs": ("x<https://e.example/" + "/" * 100 + "z> ") * 2000,
        }
        for label, body in bodies.items():
            with self.subTest(label):
                start = time.monotonic()
                str(message_body(body))
                self.assertLess(time.monotonic() - start, 3)

    def test_phish_regex_is_quick_on_hostile_input(self):
        for body in ("Reporter:" + " " * 300_000 + "!", "Reporter: " * 30_000 + "!", "Reporter: <" * 30_000 + "!",
                     "Reporter:" + " " * 100 + "<" + "a" * 300_000):
            start = time.monotonic()
            parse.phish_report(msg(STAFF, "x", body))
            self.assertLess(time.monotonic() - start, 3)

    def test_outlook_cleanup_still_works(self):
        html = str(message_body("Hi\n[cid:image001.png@01D]\nsee google.com<https://google.com/> ok"))
        self.assertNotIn("cid:", html)
        self.assertIn("google.com", html)
        self.assertNotIn("&lt;https", html)
