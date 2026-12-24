"""The IMAP+SMTP mailbox (mail/imap.py), against the in-memory servers in fake_imap.py."""

import io
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from accounts.models import User
from mail import backend, parse, processor
from mail.backend import MailError
from mail.imap import ImapMailbox, decode_folder, encode_folder, make_id, read_id
from mail.models import MailMessage, MailRule, MailState
from tickets.models import Comment, Ticket

from .fake_imap import FakeServer, FakeSMTP, Folder

MAILBOX = "helpdesk@example.com"
IMAP = dict(
    MAIL_BACKEND="imap", MAIL_IMAP_HOST="mail.example.com", MAIL_IMAP_PORT=993, MAIL_IMAP_TLS="ssl",
    MAIL_MAILBOX=MAILBOX, MAIL_USER=MAILBOX, MAIL_PASSWORD="pw", MAIL_SMTP_HOST="mail.example.com",
    MAIL_SMTP_PORT=587, MAIL_SMTP_TLS="starttls", MAIL_SMTP_USER=MAILBOX, MAIL_SMTP_PASSWORD="pw",
    MAIL_SENT_FOLDER="", MAIL_SAVE_SENT=True, MAIL_FROM_NAME="IT Help", MAIL_INTERNAL_DOMAIN="example.com",
    MAIL_DONE_FOLDER="Completed", MAIL_TICKET_MAIL="on_close", MAIL_BACKFILL_HOURS=0, MAIL_TENANT="",
    MAIL_STAFF_AUTH="lenient", MAIL_AUTH_SERV_ID="",
)


def email(sender="jordan@example.com", subject="Printer jammed", body="It is jammed again.", *, mid="<a1@example.com>",
          extra="", name="Jordan Smith", to=MAILBOX):
    lines = [f"From: {name} <{sender}>", f"To: {to}", f"Subject: {subject}", "Date: Mon, 21 Dec 2026 10:00:00 +0000"]
    if mid:
        lines.append(f"Message-ID: {mid}")
    if extra:
        lines.append(extra.strip())
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "", body, ""]
    return "\r\n".join(lines)


ATTACHED = """From: Jordan <jordan@example.com>\r
To: helpdesk@example.com\r
Subject: Logs\r
Message-ID: <att@example.com>\r
MIME-Version: 1.0\r
Content-Type: multipart/mixed; boundary="B1"\r
\r
--B1\r
Content-Type: multipart/alternative; boundary="B2"\r
\r
--B2\r
Content-Type: text/plain; charset=utf-8\r
\r
See attached.\r
--B2\r
Content-Type: multipart/related; boundary="B3"\r
\r
--B3\r
Content-Type: text/html; charset=utf-8\r
\r
<p>See <b>attached</b>.</p><img src="cid:logo">\r
--B3\r
Content-Type: image/png\r
Content-ID: <logo>\r
Content-Transfer-Encoding: base64\r
\r
iVBORw0KGgo=\r
--B3--\r
--B2--\r
--B1\r
Content-Type: application/pdf; name="report.pdf"\r
Content-Disposition: attachment; filename="report.pdf"\r
Content-Transfer-Encoding: base64\r
\r
JVBERi0xLjQK\r
--B1\r
Content-Type: message/rfc822\r
Content-Disposition: attachment; filename="fwd.eml"\r
\r
From: x@example.com\r
Subject: inner\r
\r
inner body\r
--B1--\r
"""


class ServerTestCase:
    def setUp(self):
        super().setUp()
        self.server = FakeServer()
        FakeSMTP.sent = []
        patches = [mock.patch("mail.imap.imaplib.IMAP4_SSL", side_effect=self.server.client),
                   mock.patch("mail.imap.imaplib.IMAP4", side_effect=self.server.client),
                   mock.patch("mail.imap.smtplib.SMTP", FakeSMTP),
                   mock.patch("mail.imap.smtplib.SMTP_SSL", FakeSMTP)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.mailbox = ImapMailbox()


@override_settings(**IMAP)
class ImapMailboxTests(ServerTestCase, SimpleTestCase):
    def ids(self):
        """Ids of everything in the Inbox, as a fresh first poll lists them."""
        self.mailbox.close()
        return [item_id for item_id, _ in ImapMailbox().inbox_changes("")[0]]

    def only_id(self):
        [item_id] = self.ids()
        return item_id

    def test_backend_picks_imap(self):
        self.assertEqual(backend.kind(), "imap")
        self.assertTrue(backend.configured())
        self.assertIsInstance(backend.Mailbox(), ImapMailbox)
        with self.settings(MAIL_BACKEND="", MAIL_TENANT="t"):
            self.assertEqual(backend.kind(), "graph")
        with self.settings(MAIL_PASSWORD=""):
            self.assertIn("HELPDESK_MAIL_IMAP_HOST/MAILBOX/PASSWORD", backend.missing())

    def test_changes_and_cursor(self):
        self.server.deliver(email(mid="<a1@example.com>"))
        self.server.deliver(email(mid="<a2@example.com>"), date="21-Dec-2026 11:30:00 -0500")
        changes, cursor = self.mailbox.inbox_changes("")
        self.assertEqual([c[1] for c in changes], ["2026-12-21T10:00:00+00:00", "2026-12-21T16:30:00+00:00"])
        self.assertEqual(read_id(changes[0][0])[:3], ("INBOX", "1", 1))
        self.assertEqual(read_id(changes[0][0])[4], "<a1@example.com>")
        self.assertEqual(cursor, "imap:1:2")
        self.assertEqual(self.mailbox.inbox_changes(cursor), ([], cursor))  # n:* returns the last one; skipped
        self.server.deliver(email(mid="<a3@example.com>"))
        changes, cursor = self.mailbox.inbox_changes(cursor)
        self.assertEqual([read_id(c[0])[4] for c in changes], ["<a3@example.com>"])
        # UIDVALIDITY changed (mailbox rebuilt): list everything again.
        self.server.folders["INBOX"].validity = 7
        self.mailbox.close()
        changes, cursor = self.mailbox.inbox_changes(cursor)
        self.assertEqual(len(changes), 3)
        self.assertEqual(cursor, "imap:7:3")

    def test_first_sync_skips_old_mail(self):
        self.server.deliver(email(mid="<old@example.com>"), date="01-Jan-2026 10:00:00 +0000")
        self.server.deliver(email(mid="<new@example.com>"), date="21-Dec-2026 10:00:00 +0000")
        changes, cursor = self.mailbox.inbox_changes("", since=datetime(2026, 12, 20, tzinfo=dt_timezone.utc))
        self.assertEqual([read_id(c[0])[4] for c in changes], ["<new@example.com>"])
        self.assertEqual(cursor, "imap:1:2")
        self.assertNotIn(("SEARCH", ("ALL",)), self.server.commands)

    def test_graph_cursor_starts_over(self):
        self.server.deliver(email())
        changes, _ = self.mailbox.inbox_changes("https://graph.microsoft.com/v1.0/...delta")
        self.assertEqual(len(changes), 1)

    def test_server_puts_uid_last_and_other_clients_chatter(self):
        """Items in any order, and unsolicited FETCH responses from flag changes elsewhere."""
        self.server.uid_last = True
        self.server.unsolicited = True
        self.server.deliver(email(mid="<a1@example.com>"))
        self.server.deliver(email(mid="<a2@example.com>", subject="Second"))
        changes, _ = self.mailbox.inbox_changes("")
        self.assertEqual([read_id(c[0])[2:5:2] for c in changes], [(1, "<a1@example.com>"), (2, "<a2@example.com>")])
        self.assertEqual(self.mailbox.message(changes[1][0])["subject"], "Second")

    def test_message_shape(self):
        self.server.deliver(email(
            subject="=?utf-8?q?Caf=C3=A9_printer?=",
            body="Still broken.\r\n\r\nOn Mon, Dec 21, 2026 at 9:00 AM IT Help <helpdesk@example.com> wrote:\r\n> old",
            extra="References: <root@example.com> <mid@example.com>\r\nIn-Reply-To: <mid@example.com>\r\n"
                  "Cc: Riley <riley@example.com>\r\nAuthentication-Results: mx.example.com; dmarc=pass"))
        m = self.mailbox.message(self.only_id())
        self.assertEqual(m["from"], {"emailAddress": {"address": "jordan@example.com", "name": "Jordan Smith"}})
        self.assertEqual(m["subject"], "Café printer")
        self.assertEqual(m["internetMessageId"], "<a1@example.com>")
        self.assertEqual(m["conversationId"], "<root@example.com>")
        self.assertEqual(m["referenceIds"], ["<mid@example.com>", "<root@example.com>"])
        self.assertEqual(m["uniqueBody"]["content"], "Still broken.")
        self.assertIn("> old", m["body"]["content"])
        self.assertEqual(m["ccRecipients"], [{"emailAddress": {"address": "riley@example.com", "name": "Riley"}}])
        self.assertIn({"name": "Authentication-Results", "value": "mx.example.com; dmarc=pass"},
                      m["internetMessageHeaders"])
        self.assertFalse(m["hasAttachments"])

    def test_never_marks_read(self):
        self.server.deliver(email())
        item_id = self.only_id()
        self.mailbox.message(item_id)
        self.mailbox.attachments(item_id)
        self.assertEqual(self.server.folders["INBOX"].msgs[1]["flags"], set())
        fetches = [args[1] for cmd, args in self.server.commands if cmd == "FETCH"]
        self.assertTrue(all("BODY[" not in f or "BODY.PEEK[" in f for f in fetches))

    def test_new_thread_is_its_own_conversation(self):
        self.server.deliver(email())
        m = self.mailbox.message(self.only_id())
        self.assertEqual((m["conversationId"], m["referenceIds"]), ("<a1@example.com>", []))

    def test_html_only(self):
        raw = email(body="<p>Hello&nbsp;there</p><p>Line &amp; two</p>").replace("text/plain", "text/html")
        self.server.deliver(raw)
        self.assertEqual(self.mailbox.message(self.only_id())["body"]["content"], "Hello there\nLine & two")

    def test_empty_plain_part_uses_html(self):
        raw = ATTACHED.replace("See attached.\r\n--B2", "\r\n--B2")
        self.server.deliver(raw)
        self.assertEqual(self.mailbox.message(self.only_id())["body"]["content"], "See attached.")

    def test_attachments(self):
        self.server.deliver(ATTACHED)
        item_id = self.only_id()
        m = self.mailbox.message(item_id)
        self.assertTrue(m["hasAttachments"])
        self.assertEqual(m["body"]["content"], "See attached.")
        files, skipped = self.mailbox.attachments(item_id)
        self.assertEqual([(f[0], f[1], f[3]) for f in files],
                         [("attachment.png", "image/png", True), ("report.pdf", "application/pdf", False)])
        self.assertEqual(files[1][2], b"%PDF-1.4\n")
        self.assertEqual(skipped, ["fwd.eml"])

    def test_deeply_nested_message_is_one_failure(self):
        nested = "".join(f'Content-Type: multipart/mixed; boundary="b{i}"\r\n\r\n--b{i}\r\n' for i in range(60))
        self.server.deliver(f"From: x@gmail.com\r\nSubject: bomb\r\nMessage-ID: <bomb@x>\r\nMIME-Version: 1.0\r\n{nested}"
                            "Content-Type: text/plain\r\n\r\nhi\r\n")
        with self.assertRaises(MailError) as caught:
            self.mailbox.message(self.only_id())
        self.assertEqual(caught.exception.status, 422)

    def test_too_big(self):
        self.server.deliver(email())
        item_id = self.only_id()
        with mock.patch("mail.imap.MAX_MESSAGE_BYTES", 10):
            with self.assertRaises(MailError) as caught:
                self.mailbox.message(item_id)
        self.assertEqual(caught.exception.status, 413)

    def test_no_message_id(self):
        self.server.deliver(email(mid=""))
        item_id = self.only_id()
        self.assertEqual(read_id(item_id)[4], "")
        self.assertEqual(self.mailbox.message(item_id)["subject"], "Printer jammed")
        self.assertEqual(self.mailbox.file_from_inbox(item_id, "Completed"), "moved")
        self.mailbox.close()
        # Without a Message-ID it can't be searched for once moved.
        self.assertEqual(self.mailbox.file_from_inbox(item_id, "Completed"), "gone")

    def test_unknown_message(self):
        for item_id in ("imap:bm90IGpzb24", make_id("INBOX", "1", 99, "0" * 16, "<nope@example.com>")):
            with self.assertRaises(MailError) as caught:
                self.mailbox.message(item_id)
            self.assertEqual(caught.exception.status, 404)

    def test_copied_message_id_isnt_the_same_message(self):
        """An outsider copies a real email's Message-ID. Neither listing nor finding the
        real one again (after it was filed) can land on the copy."""
        self.server.deliver(email(mid="<a1@example.com>", subject="The real one"))
        real = self.only_id()
        self.assertEqual(self.mailbox.file_from_inbox(real, "Completed"), "moved")
        self.server.deliver(email(sender="x@gmail.com", mid="<a1@example.com>", subject="Phish"))
        self.mailbox.close()
        self.assertEqual(self.mailbox.message(real)["subject"], "The real one")  # found in Completed, not the copy
        self.assertEqual(self.mailbox.file_from_inbox(real, "Completed"), "already filed")
        self.assertEqual(len(self.server.folders["Completed"].msgs), 1)
        self.assertIn(b"Phish", self.server.folders["INBOX"].msgs[2]["raw"])  # the copy wasn't touched

    def test_identical_copies_are_left_alone(self):
        self.server.deliver(email())
        item_id = self.only_id()
        self.server.folders["INBOX"].msgs = {}
        self.server.folders["Archive"] = Folder()
        self.server.deliver(email(), folder="Archive")
        self.server.deliver(email(), folder="Archive")
        self.mailbox.close()
        with self.assertRaises(MailError) as caught:
            self.mailbox.move(item_id, "Completed")
        self.assertEqual(caught.exception.status, 409)

    def test_file_from_inbox_creates_folder(self):
        self.server.deliver(email())
        item_id = self.only_id()
        self.assertEqual(self.mailbox.file_from_inbox(item_id, "Completed"), "moved")
        self.assertEqual(self.server.find("<a1@example.com>"), ("Completed", 1))
        self.assertEqual(self.mailbox.file_from_inbox(item_id, "Completed"), "already filed")
        self.server.folders["Completed"].msgs.clear()
        self.mailbox.close()
        self.assertEqual(self.mailbox.file_from_inbox(item_id, "Completed"), "gone")

    def test_move_finds_mail_filed_by_hand(self):
        self.server.deliver(email())
        item_id = self.only_id()
        self.server.folders["Riley"] = Folder()
        self.server.folders["Riley"].msgs = self.server.folders["INBOX"].msgs
        self.server.folders["INBOX"].msgs = {}
        self.mailbox.close()  # a later poll
        self.mailbox.move(item_id, "Inbox/Reports")
        self.assertEqual(self.server.find("<a1@example.com>")[0], "INBOX/Reports")

    def test_move_without_move_command(self):
        self.server.caps = "IMAP4rev1 UIDPLUS"
        self.server.deliver(email())
        self.mailbox.move(self.only_id(), "Completed")
        self.assertEqual(self.server.find("<a1@example.com>")[0], "Completed")
        self.assertEqual(self.server.folders["INBOX"].msgs, {})

    def test_without_move_or_uidplus_the_original_isnt_filed_twice(self):
        self.server.caps = "IMAP4rev1"
        self.server.deliver(email())
        item_id = self.only_id()
        self.assertEqual(self.mailbox.file_from_inbox(item_id, "Completed"), "moved")
        self.assertEqual(self.server.folders["INBOX"].msgs[1]["flags"], {"\\Deleted"})
        self.mailbox.close()
        self.assertEqual(self.mailbox.file_from_inbox(item_id, "Completed"), "already filed")
        self.assertEqual(len(self.server.folders["Completed"].msgs), 1)

    def test_dot_delimiter_under_inbox(self):
        self.server = FakeServer(delimiter=".")
        self.server.folders = {"INBOX": self.server.folders["INBOX"], "INBOX.Sent": self.server.folders["Sent"]}
        self.mailbox.close()
        with mock.patch("mail.imap.imaplib.IMAP4_SSL", side_effect=self.server.client):
            self.server.deliver(email())
            self.assertEqual(self.mailbox.sent_folder(), "INBOX.Sent")
            self.mailbox.move(self.only_id(), "Completed")
        self.assertIn("Completed", self.server.folders)

    def test_reply_threads_and_saves_to_sent(self):
        self.server.deliver(email(extra="References: <root@example.com>"))
        sent = self.mailbox.send_reply(self.only_id(), "jordan@example.com", "<p>Fixed it.</p>",
                                       "RE: [#5] Printer jammed")
        sender, to, msg = FakeSMTP.sent[0]
        self.assertEqual((sender, to), (MAILBOX, ["jordan@example.com"]))
        self.assertEqual(msg["In-Reply-To"], "<a1@example.com>")
        self.assertEqual(msg["References"], "<root@example.com> <a1@example.com>")
        self.assertEqual(msg["From"], "IT Help <helpdesk@example.com>")
        self.assertEqual(msg["X-Omnarius-Origin"], "helpdesk")
        self.assertEqual(sent["conversationId"], "<root@example.com>")
        self.assertEqual(sent["internetMessageId"], msg["Message-ID"])
        self.assertTrue(msg["Message-ID"].endswith("@example.com>"))
        plain = msg.get_body(("plain",)).get_content()
        self.assertIn("Fixed it.", plain)
        self.assertIn("> It is jammed again.", plain)
        self.assertIn("<blockquote", msg.get_body(("html",)).get_content())
        saved = self.server.folders["Sent"].msgs[1]
        self.assertEqual(saved["flags"], {"\\Seen"})
        self.assertIn(msg["Message-ID"].encode(), saved["raw"])

    def test_send_new(self):
        sent = self.mailbox.send_new("jordan@example.com", "<p>Hi</p>", "RE: [#9] New laptop")
        msg = FakeSMTP.sent[0][2]
        self.assertIsNone(msg["In-Reply-To"])
        self.assertEqual(sent["conversationId"], msg["Message-ID"])
        self.mailbox.send_new("jordan@example.com", "<p>Hi</p>", "RE: [#9] New laptop",
                              in_reply_to="<a1@example.com>", conversation="<root@example.com>")
        msg = FakeSMTP.sent[1][2]
        self.assertEqual((msg["In-Reply-To"], msg["References"]), ("<a1@example.com>", "<root@example.com> <a1@example.com>"))

    def test_refuses_outside_recipients(self):
        for to in ("someone@gmail.com", "x@example.com.evil.net", ""):
            with self.assertRaisesMessage(MailError, "Refused to send outside"):
                self.mailbox.send_new(to, "<p>Hi</p>", "Subject")
        with self.assertRaisesMessage(MailError, "exactly one person"):
            self.mailbox.send_new("jordan@example.com, riley@example.com", "<p>Hi</p>", "Subject")
        self.assertEqual(FakeSMTP.sent, [])

    def test_header_injection(self):
        self.mailbox.send_new("jordan@example.com", "<p>Hi</p>", "Hello\r\nBcc: someone@gmail.com")
        sender, to, msg = FakeSMTP.sent[0]
        self.assertEqual(to, ["jordan@example.com"])
        self.assertIsNone(msg["Bcc"])
        self.assertEqual(msg["Subject"], "Hello Bcc: someone@gmail.com")

    def test_plaintext_refused(self):
        with self.settings(MAIL_IMAP_TLS="none"):
            with self.assertRaisesMessage(MailError, "must be ssl or starttls"):
                ImapMailbox().inbox_changes("")
        with self.settings(MAIL_SMTP_TLS="none"):
            with self.assertRaisesMessage(MailError, "must be starttls or ssl"):
                self.mailbox.send_new("jordan@example.com", "<p>Hi</p>", "S")

    def test_connection_errors_become_mail_errors(self):
        with mock.patch("mail.imap.imaplib.IMAP4_SSL", side_effect=ConnectionRefusedError("refused")):
            with self.assertRaises(MailError) as caught:
                ImapMailbox().inbox_changes("")
        self.assertIsNone(caught.exception.status)

    def test_folder_names(self):
        for name in ("Completed", "Büro & Co", "日本語", "a&b"):
            self.assertEqual(decode_folder(encode_folder(name)), name)
        self.assertEqual(encode_folder("Büro & Co"), "B&APw-ro &- Co")
        self.assertEqual(decode_folder("Bad &!@- name"), "Bad &!@- name")

    def test_untyped_attachments(self):
        from mail.parse import guess_untyped
        jpeg = b"\xff\xd8\xff\xe0rest"
        self.assertEqual(guess_untyped("Captions", "application/octet-stream", jpeg), ("Captions.jpg", "image/jpeg"))
        self.assertEqual(guess_untyped("scan.JPEG", "", jpeg), ("scan.JPEG", "image/jpeg"))
        # A PDF gets its extension but stays a download: inline PDFs aren't sandboxed.
        self.assertEqual(guess_untyped("v1.2 notes", "application/octet-stream", b"%PDF-1.7"),
                         ("v1.2 notes.pdf", "application/octet-stream"))
        # A type the sender gave is kept; unknown bytes stay untyped (they download).
        self.assertEqual(guess_untyped("a.txt", "text/plain", jpeg), ("a.txt", "text/plain"))
        self.assertEqual(guess_untyped("x", "application/octet-stream", b"<html>"), ("x", "application/octet-stream"))



@override_settings(MAIL_MODE="live", MEDIA_ROOT=tempfile.mkdtemp(), **IMAP)
class ImapEndToEndTests(ServerTestCase, TestCase):
    """The real processor over the IMAP mailbox: mail in, ticket, reply out, reply back."""

    def setUp(self):
        super().setUp()
        MailRule.objects.all().delete()
        MailRule.objects.create(order=900, name="Staff mail", action=MailRule.Action.TICKET)
        state = MailState.get()
        state.started_at = datetime(2026, 1, 1, tzinfo=dt_timezone.utc)
        state.save()

    def poll(self):
        records = processor.poll(self.mailbox)
        self.mailbox.close()
        return records

    def test_round_trip(self):
        from mail.outbound import email_comment

        self.server.deliver(ATTACHED)
        [record] = self.poll()
        self.assertEqual((record.decision, record.state), ("ticket", "done"))
        ticket = record.ticket
        self.assertEqual(ticket.description, "See attached.")
        self.assertEqual(sorted(a.filename for a in ticket.attachments.all()), ["report.pdf"])
        self.assertEqual(self.server.find("<att@example.com>")[0], "INBOX")  # stays until the ticket closes

        tech = User.objects.create(username="tech", email="tech@example.com", role=User.Role.TECH)
        comment = Comment.objects.create(ticket=ticket, author=tech, body="On it.", is_public=True)
        with mock.patch("mail.outbound.Mailbox", return_value=self.mailbox):
            self.assertEqual(email_comment(comment), "Emailed to jordan@example.com")
        reply_out = FakeSMTP.sent[0][2]
        self.assertEqual(reply_out["Subject"], f"RE: [#{ticket.pk}] Logs")
        self.assertEqual(self.poll(), [])  # our own copy in Sent isn't added again

        # Jordan answers without the [#n] tag: the thread still finds the ticket.
        self.server.deliver(email(subject="Re: Logs", mid="<a9@example.com>", body="Thanks!",
                                  extra=f"In-Reply-To: {reply_out['Message-ID']}\r\n"
                                        f"References: <att@example.com> {reply_out['Message-ID']}"))
        [reply] = self.poll()
        self.assertEqual((reply.decision, reply.ticket), ("reply", ticket))
        self.assertEqual(ticket.comments.filter(author__email="jordan@example.com").get().body, "Thanks!")

        ticket.status = Ticket.Status.CLOSED
        ticket.save()
        self.poll()
        self.assertEqual(self.server.find("<att@example.com>")[0], "Completed")
        self.assertEqual(self.server.find("<a9@example.com>")[0], "Completed")

    def test_outside_sender_waits_in_triage(self):
        self.server.deliver(email(sender="someone@gmail.com"))
        [record] = self.poll()
        self.assertEqual((record.decision, record.state), ("triage", "pending"))
        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(self.server.find("<a1@example.com>")[0], "INBOX")

    def test_too_big_doesnt_block_the_rest(self):
        self.server.deliver(email(mid="<big@example.com>", body="x" * 5000))
        self.server.deliver(email(mid="<small@example.com>"))
        with mock.patch("mail.imap.MAX_MESSAGE_BYTES", 2000):
            records = self.poll()
        self.assertEqual(MailMessage.objects.get(internet_message_id__startswith="graph:").state, "error")
        self.assertEqual([r.internet_message_id for r in records], ["<small@example.com>"])

    def test_malformed_message_doesnt_block_the_rest(self):
        nested = "".join(f'Content-Type: multipart/mixed; boundary="b{i}"\r\n\r\n--b{i}\r\n' for i in range(60))
        self.server.deliver(f"From: x@gmail.com\r\nSubject: bomb\r\nMessage-ID: <bomb@x>\r\nMIME-Version: 1.0\r\n"
                            f"{nested}Content-Type: text/plain\r\n\r\nhi\r\n")
        self.server.deliver(email(mid="<small@example.com>"))
        records = self.poll()
        self.assertEqual([r.internet_message_id for r in records], ["<small@example.com>"])
        bad = MailMessage.objects.get(internet_message_id__startswith="graph:")
        self.assertIn("can't be read", bad.detail)
        self.assertEqual(MailState.get().last_error, "")  # the pass finished; the cursor moved on

    def make_ticket_and_reply(self):
        from mail.outbound import email_comment

        self.server.deliver(email(subject="Monitor dead", mid="<m1@example.com>"))
        [record] = self.poll()
        tech = User.objects.create(username="tech", email="tech@example.com", role=User.Role.TECH)
        comment = Comment.objects.create(ticket=record.ticket, author=tech, body="On it.", is_public=True)
        with mock.patch("mail.outbound.Mailbox", return_value=self.mailbox):
            status = email_comment(comment)
        return record.ticket, status

    def test_closing_reply_says_so(self):
        from mail.outbound import CLOSED_NOTE, email_comment

        self.server.deliver(email(subject="Monitor dead", mid="<m1@example.com>"))
        [record] = self.poll()
        tech = User.objects.create(username="tech", email="tech@example.com", role=User.Role.TECH)
        for closed in (False, True):
            comment = Comment.objects.create(ticket=record.ticket, author=tech, body="Fixed.", is_public=True)
            with mock.patch("mail.outbound.Mailbox", return_value=self.mailbox):
                email_comment(comment, closed=closed)
        plain = [m.get_body(("plain",)).get_content() for _, _, m in FakeSMTP.sent]
        self.assertNotIn("now closed", plain[0])
        self.assertIn(CLOSED_NOTE, plain[1].replace("\n", " "))
        self.assertIn("Sent: Mon, Dec 21, 2026 5:00 AM", plain[1])  # readable, in the helpdesk's time zone

    def test_reply_with_only_in_reply_to(self):
        ticket, _ = self.make_ticket_and_reply()
        ours = FakeSMTP.sent[0][2]["Message-ID"]
        self.server.deliver(email(subject="Monitor", mid="<m2@example.com>", body="Still dead",
                                  extra=f"In-Reply-To: {ours}"))
        [reply] = self.poll()
        self.assertEqual((reply.decision, reply.ticket), ("reply", ticket))

    def test_outsider_references_dont_join_a_ticket(self):
        ticket, _ = self.make_ticket_and_reply()
        self.server.deliver(email(sender="x@gmail.com", subject="hi", mid="<m3@gmail.com>",
                                  extra="References: <m1@example.com>"))
        [record] = self.poll()
        self.assertEqual((record.decision, record.ticket), ("triage", ticket))  # offered to a tech, not added
        self.assertEqual(ticket.comments.count(), 1)

    def test_reply_when_the_email_is_gone(self):
        self.server.deliver(email(subject="Monitor dead", mid="<m1@example.com>"))
        [record] = self.poll()
        self.server.folders["INBOX"].msgs.clear()  # someone emptied it
        from mail.outbound import email_comment
        tech = User.objects.create(username="tech", email="tech@example.com", role=User.Role.TECH)
        comment = Comment.objects.create(ticket=record.ticket, author=tech, body="On it.", is_public=True)
        with mock.patch("mail.outbound.Mailbox", return_value=self.mailbox):
            self.assertEqual(email_comment(comment), "Emailed to jordan@example.com")
        msg = FakeSMTP.sent[0][2]
        self.assertEqual(msg["In-Reply-To"], "<m1@example.com>")
        self.assertIn("On it.", msg.get_body(("plain",)).get_content())


DELIVERY = ("Received", "from mail.example.com ([192.0.2.25]) by mx1 with LMTP id a1B2c3 "
                        "(envelope-from <jordan@example.com>) for <helpdesk@example.com>; Mon, 21 Dec 2026 22:57:28 -0500")
LOGGED_IN = ("Received", "from [127.0.0.1] (localhost [127.0.0.1]) by localhost (Mailerdaemon) with ESMTPSA "
                         "id 450FB8F098 for <helpdesk@example.com>; Mon, 21 Dec 2026 22:57:28 -0500 (EST)")
FROM_INTERNET = ("Received", "from mail-yw1-x112a.google.com (mail-yw1-x112a.google.com [2607:f8b0::112a]) "
                             "(using TLSv1.3) by mail.example.com (Postfix) with ESMTPS id 1A2B3C "
                             "for <helpdesk@example.com>; Mon, 21 Dec 2026 23:00:42 -0500 (EST)")


def staff_mail(*headers, sender="jordan@example.com"):
    return {"from": {"emailAddress": {"address": sender, "name": ""}},
            "internetMessageHeaders": [{"name": k, "value": v} for k, v in headers]}


@override_settings(**{**IMAP, "MAIL_STAFF_AUTH": "strict"})
class ImapStrictTests(SimpleTestCase):
    """HELPDESK_MAIL_STAFF_AUTH=strict on an IMAP server (headers as mailcow writes them)."""

    def test_logged_in_staff_pass(self):
        self.assertTrue(parse.from_staff(staff_mail(DELIVERY, LOGGED_IN)))

    def test_forgery_from_the_internet_is_held(self):
        self.assertFalse(parse.from_staff(staff_mail(DELIVERY, FROM_INTERNET)))
        # The forger adds a "logged in" line of their own: it's below ours, so it doesn't count.
        self.assertFalse(parse.from_staff(staff_mail(DELIVERY, FROM_INTERNET, LOGGED_IN)))

    def test_authenticated_delivery_isnt_a_login(self):
        """LMTPA: the mail server logged in to its own delivery agent, for every message."""
        lmtpa = ("Received", "from mail.example.com by store.example.com with LMTPA id 7; Mon, 21 Dec 2026")
        self.assertFalse(parse.from_staff(staff_mail(lmtpa, FROM_INTERNET)))
        self.assertTrue(parse.from_staff(staff_mail(lmtpa, LOGGED_IN)))

    def test_login_word_in_a_comment_doesnt_count(self):
        sneaky = ("Received", "from evil (helo says with ESMTPSA) by mail.example.com with ESMTPS id 9")
        self.assertFalse(parse.from_staff(staff_mail(DELIVERY, sneaky)))

    def test_two_senders_never_staff(self):
        two = staff_mail(DELIVERY, LOGGED_IN, ("From", "jordan@example.com"), ("From", "boss@example.com"))
        self.assertFalse(parse.from_staff(two))
        both = staff_mail(DELIVERY, LOGGED_IN, ("From", "jordan@example.com, x@gmail.com"))
        self.assertFalse(parse.from_staff(both))
        self.assertTrue(parse.from_staff(staff_mail(DELIVERY, LOGGED_IN, ("From", "Jordan <jordan@example.com>"))))

    def test_exchange_header_means_nothing_here(self):
        forged = ("X-MS-Exchange-Organization-AuthAs", "Internal")
        self.assertFalse(parse.from_staff(staff_mail(DELIVERY, FROM_INTERNET, forged)))

    def test_no_received_lines(self):
        self.assertFalse(parse.from_staff(staff_mail()))
        self.assertFalse(parse.from_staff(staff_mail(DELIVERY)))

    def test_outside_sender_never_staff(self):
        self.assertFalse(parse.from_staff(staff_mail(DELIVERY, LOGGED_IN, sender="jordan@gmail.com")))

    def test_failed_check_still_wins(self):
        failed = ("Authentication-Results", "mail.example.com; dmarc=fail header.from=example.com")
        self.assertFalse(parse.from_staff(staff_mail(failed, DELIVERY, LOGGED_IN)))

    def test_own_dmarc_pass_is_opt_in(self):
        stamp = ("Authentication-Results", "mail.example.com; dkim=pass header.d=example.com; "
                                           "dmarc=pass (policy=reject) header.from=example.com; spf=pass")
        message = staff_mail(stamp, DELIVERY, FROM_INTERNET)
        self.assertFalse(parse.from_staff(message))
        with self.settings(MAIL_AUTH_SERV_ID="mail.example.com"):
            self.assertTrue(parse.from_staff(message))
            # Someone else's stamp, or one for a look-alike domain, doesn't count.
            other = ("Authentication-Results", "mx.google.com; dmarc=pass header.from=example.com")
            self.assertFalse(parse.from_staff(staff_mail(other, DELIVERY, FROM_INTERNET)))
            lookalike = ("Authentication-Results", "mail.example.com; dmarc=pass header.from=example.com.evil.net")
            self.assertFalse(parse.from_staff(staff_mail(lookalike, DELIVERY, FROM_INTERNET)))
            in_comment = ("Authentication-Results",
                          "mail.example.com; dmarc=none (diagnostic dmarc=pass header.from=example.com)")
            self.assertFalse(parse.from_staff(staff_mail(in_comment, DELIVERY, FROM_INTERNET)))

    def test_graph_keeps_exchange_rule(self):
        with self.settings(MAIL_BACKEND="graph"):
            self.assertFalse(parse.from_staff(staff_mail(DELIVERY, LOGGED_IN)))
            self.assertTrue(parse.from_staff(staff_mail(("X-MS-Exchange-Organization-AuthAs", "Internal"))))


@override_settings(**{**IMAP, "MAIL_STAFF_AUTH": "strict"})
class ImapReplayTests(ServerTestCase, TestCase):
    """manage.py mail_replay on an IMAP mailbox: read-only, every folder but Sent."""

    def deliver(self, *headers, folder="INBOX", days_ago=1, sender="jordan@example.com", mid="<r1@example.com>",
                subject="Printer jammed"):
        when = datetime.now(dt_timezone.utc) - timedelta(days=days_ago)
        lines = "".join(f"{k}: {v}\r\n" for k, v in headers)
        raw = lines + email(sender, subject, mid=mid)
        self.server.folders.setdefault(folder, Folder())
        return self.server.deliver(raw, folder, date=when.strftime("%d-%b-%Y %H:%M:%S +0000"))

    def replay(self, *args):
        out = io.StringIO()
        call_command("mail_replay", *args, stdout=out)
        return out.getvalue()

    def test_counts_staff_and_held_mail_without_touching_anything(self):
        self.deliver(DELIVERY, LOGGED_IN, mid="<s1@example.com>")
        self.deliver(DELIVERY, LOGGED_IN, folder="Completed", mid="<s2@example.com>")
        self.deliver(DELIVERY, FROM_INTERNET, mid="<f1@example.com>", subject="Wire the money")
        self.deliver(DELIVERY, FROM_INTERNET, sender="someone@gmail.com", mid="<o1@example.com>")
        self.deliver(LOGGED_IN, folder="Sent", sender=MAILBOX, mid="<sent@example.com>")
        self.deliver(DELIVERY, LOGGED_IN, days_ago=90, mid="<old@example.com>")
        before = {name: {u: (dict(m), set(m["flags"])) for u, m in f.msgs.items()}
                  for name, f in self.server.folders.items()}

        out = self.replay("--days", "30")

        self.assertIn("4 messages, last 30 days", out)
        self.assertRegex(out, r"2  would pass HELPDESK_MAIL_STAFF_AUTH=strict")
        self.assertRegex(out, r"1  would be held under strict")
        self.assertRegex(out, r"1  arrived with ESMTPS")
        self.assertIn("Wire the money", out)
        self.assertIn("filed in: completed", out)
        self.assertNotIn("sent@example.com", out)
        after = {name: {u: (dict(m), set(m["flags"])) for u, m in f.msgs.items()}
                 for name, f in self.server.folders.items()}
        self.assertEqual(before, after)  # nothing moved, nothing marked read
        self.assertEqual({c.upper() for c, _ in self.server.commands} - {"SEARCH", "FETCH"}, set())

    def test_unreadable_mail_is_counted_not_fatal(self):
        self.deliver(DELIVERY, LOGGED_IN, mid="<s1@example.com>")
        self.deliver(DELIVERY, LOGGED_IN, mid="<big@example.com>")
        with mock.patch("mail.imap.MAX_MESSAGE_BYTES", 2000):
            self.server.folders["INBOX"].msgs[2]["raw"] += b"x" * 3000
            out = self.replay()
        self.assertIn("1 messages", out)
        self.assertIn("Not read (skipped):", out)
        self.assertIn("too big", out)

    def test_graph_mailbox_still_works(self):
        """The same command on Microsoft 365."""
        fake = mock.Mock()
        fake.folders.return_value = {"inbox": "F1", "sent items": "F2"}
        internal = [{"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}]
        fake.request.side_effect = [
            {"value": [{"from": {"emailAddress": {"address": "jordan@example.com"}}, "subject": "Help",
                        "parentFolderId": "F1", "internetMessageHeaders": internal},
                       {"from": {"emailAddress": {"address": "boss@example.com"}}, "subject": "Forged",
                        "parentFolderId": "F1", "internetMessageHeaders": []}],
             "@odata.nextLink": "next"},
            {"value": [{"from": {"emailAddress": {"address": "jordan@example.com"}}, "subject": "Mine",
                        "parentFolderId": "F2", "internetMessageHeaders": internal}]},
        ]
        with self.settings(MAIL_BACKEND="graph", MAIL_TENANT="t"), \
                mock.patch("mail.management.commands.mail_replay.Mailbox", return_value=fake):
            out = self.replay()
        self.assertIn("2 messages", out)
        self.assertRegex(out, r"1  would pass HELPDESK_MAIL_STAFF_AUTH=strict")
        self.assertRegex(out, r"1  Exchange didn't mark it Internal")
        self.assertEqual(fake.request.call_count, 2)


@override_settings(**IMAP)
class SettingsTestMailTests(ServerTestCase, TestCase):
    def test_signs_in_to_both_without_reading_or_sending(self):
        from siteconfig.views import test_mail
        results = test_mail()
        self.assertTrue(all(ok for ok, _ in results), results)
        self.assertIn("IMAP: signed in", results[0][1])
        self.assertIn("SMTP: signed in", results[1][1])
        self.assertEqual(FakeSMTP.sent, [])
        self.assertFalse(any(c.upper() == "FETCH" for c, _ in self.server.commands))
