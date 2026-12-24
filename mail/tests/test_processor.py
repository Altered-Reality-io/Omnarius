import itertools
import tempfile
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from mail import parse, processor
from mail.graph import GraphError
from mail.models import MailMessage, MailRule, MailState
from tickets.models import Comment, Ticket

MAILBOX = "support@example.com"
D = MailMessage.Decision
S = MailMessage.State
counter = itertools.count(1)


def msg(sender, subject, body="", *, name="", headers=(), conversation=None, attachments=False, received=None):
    n = next(counter)
    return {
        "id": f"graph-{n}", "internetMessageId": f"<m{n}@example>",
        "conversationId": conversation or f"conv-{n}",
        "receivedDateTime": (received or timezone.now()).isoformat(),
        "from": {"emailAddress": {"address": sender, "name": name}},
        "subject": subject, "bodyPreview": body[:100],
        "body": {"contentType": "text", "content": body},
        "uniqueBody": {"contentType": "text", "content": body.split("\n-----", 1)[0]},
        "hasAttachments": attachments,
        "internetMessageHeaders": [{"name": k, "value": v} for k, v in headers],
    }


class FakeMailbox:
    def __init__(self, messages=()):
        self.messages = {m["id"]: m for m in messages}
        self.moves = []
        self.files = []

    sent = ()

    def inbox_changes(self, delta_link="", since=None):
        return [(m["id"], m["receivedDateTime"]) for m in self.messages.values()], "delta-2"

    def folder_changes(self, folder, delta_link="", since=None):
        return [(m["id"], m["receivedDateTime"]) for m in self.sent], "sent-delta-2"

    def message(self, graph_id):
        return self.messages.get(graph_id) or {m["id"]: m for m in self.sent}[graph_id]

    def attachments(self, graph_id):
        return self.files, []

    def move(self, graph_id, folder):
        self.moves.append((graph_id, folder))

    def file_from_inbox(self, graph_id, folder):
        if graph_id in self.gone:
            return "gone"
        if graph_id in self.filed_by_hand:
            return "already filed"
        self.move(graph_id, folder)
        return "moved"

    filed_by_hand = ()
    gone = ()


class Unavailable(FakeMailbox):
    """Graph answering 503 to every move, as during an Exchange Online incident."""

    def move(self, graph_id, folder):
        raise GraphError("Service Unavailable", status=503)


class MailboxSwitchTests(TestCase):
    """The settings now point at another mailbox: don't use the old one's cursors or IDs."""

    def setUp(self):
        self.mailbox = FakeMailbox()

    def test_first_poll_after_upgrade_keeps_going(self):
        MailState.objects.create(pk=1, delta_link="delta-1", started_at=timezone.now() - timedelta(days=9))
        with self.settings(MAIL_BACKEND="graph"):
            from mail.backend import identity
            seen = []
            self.mailbox.inbox_changes = lambda delta_link="", since=None: seen.append(delta_link) or ([], "d2")
            processor.poll(self.mailbox)
            self.assertEqual(seen, ["delta-1"])
            self.assertEqual(MailState.get().mailbox, identity())

    def test_new_mailbox_starts_over(self):
        old = timezone.now() - timedelta(days=9)
        MailState.objects.create(pk=1, delta_link="delta-1", sent_delta_link="s-1", started_at=old,
                                 mailbox="imap:old@example.com@mail.example.com")
        waiting = MailMessage.objects.create(internet_message_id="<w@x>", graph_id="INBOX:1:5", received_at=old,
                                             decision=D.FILE, state=S.DONE, folder="Completed")
        failed = MailMessage.objects.create(internet_message_id="<f@x>", graph_id="INBOX:1:6", received_at=old,
                                            decision=D.TICKET, state=S.ERROR, retry_at=timezone.now())
        triage = MailMessage.objects.create(internet_message_id="<t@x>", graph_id="INBOX:1:7", received_at=old,
                                            decision=D.TRIAGE, state=S.PENDING)
        seen = []
        self.mailbox.inbox_changes = lambda delta_link="", since=None: seen.append(delta_link) or ([], "d2")
        with self.settings(MAIL_BACKEND="imap", MAIL_MAILBOX="new@example.com", MAIL_IMAP_HOST="mail.example.com",
                           MAIL_USER="new@example.com", MAIL_IMAP_PORT=993, MAIL_BACKFILL_HOURS=0, MAIL_MODE="live"), \
                self.assertLogs("mail.processor", "WARNING"):
            processor.poll(self.mailbox)
        self.assertEqual(seen, [""])
        state = MailState.get()
        self.assertEqual(state.mailbox, "imap:new@example.com (new@example.com@mail.example.com:993)")
        self.assertGreater(state.started_at, old)
        for row in (waiting, failed, triage):
            row.refresh_from_db()
        self.assertIsNotNone(waiting.filed_at)
        self.assertEqual((failed.state, failed.retry_at), (S.IGNORED, None))  # Retry can't reach it
        self.assertEqual(triage.state, S.IGNORED)  # nor the Triage buttons
        self.assertIn("still in the old one", triage.detail)
        self.assertEqual(self.mailbox.moves, [])


PROOFPOINT = "re:^do-not-reply@proofpointessentials\\.com$"
ESET = "re:^avalerts@example\\.net$"
# Rules a real site added on top of the starting ones (migration 0002): a shared robot sender
# with some mail filed and the rest a ticket or Triage.
SITE_RULES = [
    (160, "Proofpoint filter notifications", PROOFPOINT, "Filter Notification", "", "file", "DMARC Reports", ""),
    (170, "Proofpoint quarantine digest", PROOFPOINT, "Quarantine Digest", "", "file", "", ""),
    (180, "Proofpoint filter alerts", PROOFPOINT, "Alert: Filter triggered", "", "triage", "", ""),
    (200, "ESET: KnowBe4 phishing simulations", ESET, "", "Phishing.KnowBe4", "file", "", ""),
    (201, "ESET: update downloaded", ESET, "", "An update to version", "file", "", ""),
    (202, "ESET: limited cloud connectivity", ESET, "", "limited Direct Cloud connectivity", "file", "", ""),
    (203, "ESET: outdated OS", ESET, "", "operating system is outdated", "file", "", ""),
    (210, "ESET anything else", ESET, "", "", "ticket", "", ""),
]


@override_settings(MAIL_MAILBOX=MAILBOX, MAIL_INTERNAL_DOMAIN="example.com",
                   MAIL_DONE_FOLDER="Completed", MAIL_BACKFILL_HOURS=0, MAIL_TICKET_MAIL="on_close",
                   MEDIA_ROOT=tempfile.mkdtemp(), MAIL_STAFF_AUTH="lenient")  # test mail has no Exchange headers
class ProcessorTests(TestCase):
    def setUp(self):
        for order, name, sender, subject, body, action, folder, note in SITE_RULES:
            MailRule.objects.create(order=order, name=name, sender=sender, subject=subject, body=body,
                                    action=action, folder=folder, note=note)

    def run_one(self, message, mailbox=None):
        mailbox = mailbox or FakeMailbox([message])
        # As in a poll: the email is filed once the database work is committed.
        with self.captureOnCommitCallbacks(execute=True):
            record = processor.process(message, mailbox)
        if record.pk:
            record.refresh_from_db()
        return record, mailbox

    # --- the starting rules (migration 0002) plus SITE_RULES ---

    def test_starting_rules_route_known_mail(self):
        cases = [
            ("o365mc@microsoft.com", "EX123: Exchange Online Service Health Incident", "", D.FILE, "Completed"),
            ("noreply-dmarc-support@google.com", "Report domain: example.com Submitter: google.com", "",
             D.FILE, "Completed"),
            ("avalerts@example.net", "ESET Endpoint Security: Threat alert",
             "During execution of Update on the computer D-1: The installed operating system is outdated.",
             D.FILE, "Completed"),
            ("avalerts@example.net", "ESET Endpoint Security: Threat alert",
             "Threat Trojan.Win32/Agent found in C:\\Users\\x\\evil.exe", D.TRIAGE, ""),  # outside: a tech decides
            ("avalerts@example.net", "ESET Endpoint Security: Threat alert",
             "Module Email filter - Outlook - Threat Alert triggered on device D-1: from: \"HR\" <hr@x> with subject\n"
             "Payroll contains probably a variant of PDF/Phishing.KnowBe4.B trojan.", D.FILE, "Completed"),
            ("postmaster@example.org", "Undeliverable: hi", "", D.FILE, "Completed"),
            ("pat.lee@example.com", "Printer jammed again", "help", D.TICKET, "Completed"),
            ("support@digitalocean.com", "Your invoice", "", D.TRIAGE, ""),
        ]
        for sender, subject, body, decision, folder in cases:
            with self.subTest(subject=subject, body=body[:30]):
                record, _ = self.run_one(msg(sender, subject, body))
                self.assertEqual((record.decision, record.folder), (decision, folder))

    def test_shadow_mode_touches_nothing(self):
        with self.settings(MAIL_MODE="shadow"):
            record, mailbox = self.run_one(msg("pat.lee@example.com", "Printer jammed", "help"))
        self.assertEqual((record.decision, record.state), (D.TICKET, S.SHADOW))
        self.assertFalse(Ticket.objects.exists())
        self.assertFalse(User.objects.filter(email="pat.lee@example.com").exists())
        self.assertEqual(mailbox.moves, [])

    @override_settings(MAIL_MODE="shadow", MAIL_LIVE_SENDERS=["jordan.smith@example.com"])
    def test_test_senders_are_live_in_shadow_mode(self):
        mine, mailbox = self.run_one(msg("Jordan.Smith@example.com", "Test printer", "x"))
        self.assertEqual(mine.state, S.DONE)
        self.assertIsNotNone(mine.ticket)
        theirs, mailbox2 = self.run_one(msg("pat.lee@example.com", "Real request", "x"))
        self.assertEqual((theirs.state, theirs.ticket), (S.SHADOW, None))
        mine.ticket.status = Ticket.Status.CLOSED
        mine.ticket.save()
        processor.file_outstanding(mailbox)
        self.assertEqual(mailbox.moves, [(mine.graph_id, "Completed")])

    def sent_reply(self, conversation, to="drew.lane@example.com", body="Rebooted it, try now"):
        m = msg(MAILBOX, "RE: VPN down", body + "\n----- quoted", conversation=conversation)
        m["toRecipients"] = [{"emailAddress": {"address": to}}]
        return m

    @override_settings(MAIL_MODE="live")
    def test_outlook_reply_from_support_becomes_comment(self):
        first, _ = self.run_one(msg("drew.lane@example.com", "VPN down", "help", conversation="c-5"))
        ticket = first.ticket
        unrelated = self.sent_reply("c-other")
        mailbox = FakeMailbox()
        mailbox.sent = [self.sent_reply("c-5"), unrelated]
        MailState.objects.create(pk=1, started_at=timezone.now() - timedelta(minutes=5))
        records = processor.poll(mailbox)
        self.assertEqual([(r.decision, r.state, r.ticket) for r in records], [(D.SENT, S.DONE, ticket)])
        comment = ticket.comments.get(body__contains="Rebooted")
        self.assertTrue(comment.is_public)
        self.assertTrue(comment.body.startswith(f"Sent from {MAILBOX} in Outlook to drew.lane@"))
        self.assertNotIn("quoted", comment.body)
        ticket.refresh_from_db()
        self.assertIsNotNone(ticket.first_response_at)
        self.assertEqual(mailbox.moves, [])  # sent mail stays in Sent Items
        self.assertFalse(MailMessage.objects.filter(internet_message_id=unrelated["internetMessageId"]).exists())

    @override_settings(MAIL_MODE="live")
    def test_outlook_reply_that_failed_is_retried(self):
        first, _ = self.run_one(msg("drew.lane@example.com", "VPN down", "help", conversation="c-9"))
        reply = self.sent_reply("c-9")

        class Throttled(FakeMailbox):
            def attachments(self, graph_id):
                raise RuntimeError("429 throttled")

        reply["hasAttachments"] = True
        record = processor.process_sent(reply, Throttled())
        self.assertEqual(record.state, S.ERROR)
        self.assertIsNotNone(record.retry_at)
        self.assertFalse(first.ticket.comments.filter(body__contains="Rebooted").exists())

        mailbox = FakeMailbox()
        mailbox.sent = [reply]
        MailMessage.objects.filter(pk=record.pk).update(retry_at=timezone.now())
        processor.retry_failed(mailbox)
        record.refresh_from_db()
        self.assertEqual(record.state, S.DONE)
        self.assertEqual(first.ticket.comments.filter(body__contains="Rebooted").count(), 1)

    @override_settings(MAIL_MODE="shadow", MAIL_LIVE_SENDERS=["jordan.smith@example.com"])
    def test_outlook_reply_is_live_only_to_test_senders(self):
        ticket = Ticket.objects.create(summary="Test")
        MailMessage.objects.create(internet_message_id="<t>", graph_id="g", conversation_id="c-7",
                                   received_at=timezone.now(), from_address="jordan.smith@example.com",
                                   decision=D.TICKET, state=S.DONE, ticket=ticket)
        to_jordan = processor.process_sent(self.sent_reply("c-7", to="jordan.smith@example.com"), FakeMailbox())
        to_drew = processor.process_sent(self.sent_reply("c-7"), FakeMailbox())
        self.assertEqual((to_jordan.state, to_drew.state), (S.DONE, S.SHADOW))
        self.assertEqual(ticket.comments.count(), 1)

    # --- live mode ---

    @override_settings(MAIL_MODE="live")
    def test_staff_mail_becomes_ticket_and_stays_in_inbox(self):
        message = msg("Pat.Lee@example.com", "RE: Printer jammed", "Tray 2 again", name="Pat Lee",
                      attachments=True)
        mailbox = FakeMailbox([message])
        mailbox.files = [("shot.png", "image/png", b"x" * 30000, True), ("logo.png", "image/png", b"x" * 500, True)]
        record, _ = self.run_one(message, mailbox)
        ticket = record.ticket
        self.assertEqual(record.state, S.DONE)
        self.assertEqual(ticket.summary, "Printer jammed")
        self.assertEqual(ticket.source, Ticket.Source.EMAIL)
        self.assertEqual(ticket.requester.email, "pat.lee@example.com")
        self.assertEqual(ticket.requester.display_name, "Pat Lee")
        self.assertEqual([a.filename for a in ticket.attachments.all()], ["shot.png"])  # logo skipped
        self.assertEqual(mailbox.moves, [])  # the Inbox is the queue until the ticket closes
        self.assertTrue(record.waits_for_close)

    @override_settings(MAIL_MODE="live")
    def test_closing_the_ticket_files_all_its_mail(self):
        first = msg("drew.lane@example.com", "VPN down", "help", conversation="c-9")
        reply = msg("drew.lane@example.com", "RE: VPN down", "still", conversation="c-9")
        by_hand = msg("drew.lane@example.com", "RE: VPN down", "and again", conversation="c-9")
        mailbox = FakeMailbox([first, reply, by_hand])
        mailbox.filed_by_hand = {by_hand["id"]}
        records = [processor.process(m, mailbox) for m in (first, reply, by_hand)]
        ticket = records[0].ticket
        self.assertEqual(processor.file_outstanding(mailbox), [])  # still open: nothing moves

        ticket.status = Ticket.Status.CLOSED
        ticket.save()
        self.assertEqual(len(processor.file_outstanding(mailbox)), 3)
        self.assertEqual(mailbox.moves, [(first["id"], "Completed"), (reply["id"], "Completed")])
        records[2].refresh_from_db()
        self.assertIn("already filed", records[2].detail)
        self.assertEqual(processor.file_outstanding(mailbox), [])  # each email is filed once

    @override_settings(MAIL_MODE="live", MAIL_TICKET_MAIL="immediately")
    def test_immediately_files_ticket_mail_at_once(self):
        record, mailbox = self.run_one(msg("pat.lee@example.com", "Mouse", ""))
        self.assertEqual(mailbox.moves, [(record.graph_id, "Completed")])
        self.assertIsNotNone(record.filed_at)

    @override_settings(MAIL_MODE="live")
    def test_outside_sender_gets_no_account_or_ticket(self):
        record, _ = self.run_one(msg("avalerts@example.net", "ESET Endpoint Security: Threat alert",
                                     "Threat found"))
        self.assertEqual((record.decision, record.state, record.ticket), (D.TRIAGE, S.PENDING, None))
        self.assertIn("Outside sender", record.detail)
        self.assertFalse(User.objects.filter(email="avalerts@example.net").exists())

    @override_settings(MAIL_MODE="live")
    def test_reply_by_tag_or_conversation_adds_comment_and_reopens(self):
        first, _ = self.run_one(msg("drew.lane@example.com", "VPN down", "help", conversation="c-1"))
        ticket = first.ticket
        ticket.status = Ticket.Status.CLOSED
        ticket.save()

        by_conv, _ = self.run_one(msg("drew.lane@example.com", "RE: VPN down",
                                      "Still down\n----- quoted", conversation="c-1"))
        self.assertEqual((by_conv.decision, by_conv.ticket), (D.REPLY, ticket))
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, Ticket.Status.OPEN)
        self.assertEqual(ticket.comments.filter(kind=Comment.Kind.COMMENT).get().body, "Still down")

        by_tag, _ = self.run_one(msg("pat.lee@example.com", f"RE: [#{ticket.pk}] VPN down", "Same here"))
        self.assertEqual((by_tag.decision, by_tag.ticket), (D.REPLY, ticket))
        self.assertTrue(ticket.comments.filter(body="Same here").exists())

    @override_settings(MAIL_MODE="live")
    def test_auto_reply_never_comments(self):
        ticket = Ticket.objects.create(summary="VPN")
        record, _ = self.run_one(msg("drew.lane@example.com", f"Automatic reply: [#{ticket.pk}] VPN",
                                     "I'm out", headers=[("Auto-Submitted", "auto-replied")]))
        self.assertEqual((record.decision, record.rule.name), (D.FILE, "Automatic replies"))
        self.assertFalse(ticket.comments.exists())

    @override_settings(MAIL_MODE="live")
    def test_own_mail_is_skipped(self):
        record, mailbox = self.run_one(msg(MAILBOX, "FW: something", ""))
        self.assertEqual((record.decision, record.state), (D.OWN, S.DONE))
        self.assertEqual(mailbox.moves, [])

    @override_settings(MAIL_MODE="live")
    def test_phish_report_ticket_with_category_and_dedupe(self):
        body = ("The following information was sent by the user who reported this email.\n"
                "Reporter: Sam Park <sam.park@example.com>\nDisposition: Phish\nUser Comments:")
        first, _ = self.run_one(msg("sam.park@example.com", "[Phish Alert] Approved Settlement", body))
        ticket = first.ticket
        self.assertEqual(ticket.summary, "Phish report: Approved Settlement")
        self.assertEqual(ticket.category.name, "Phishing report")
        self.assertEqual(ticket.requester.email, "sam.park@example.com")
        self.assertIn("Disposition: Phish", ticket.description)

        twin, _ = self.run_one(msg("sam.park@example.com", "Phishing:Approved Settlement", body))
        self.assertEqual(twin.ticket, ticket)
        self.assertEqual(Ticket.objects.count(), 1)

    @override_settings(MAIL_MODE="live")
    def test_triage_waits_then_tech_decides(self):
        tech = User.objects.create(username="jordan", role=User.Role.TECH)
        record, mailbox = self.run_one(msg("support@digitalocean.com", "Droplet maintenance", "notice"))
        self.assertEqual(record.state, S.PENDING)
        self.assertEqual(mailbox.moves, [])

        processor.triage_ignore(record, mailbox, tech, always=True)
        self.assertEqual(record.state, S.IGNORED)
        self.assertEqual(mailbox.moves, [(record.graph_id, "Completed")])
        again, _ = self.run_one(msg("support@digitalocean.com", "Another notice", ""))
        self.assertEqual((again.decision, again.rule), (D.FILE, record.rule))
        self.assertIsNone(parse.first_match(MailRule.objects.filter(pk=record.rule.pk), "x@digitalocean.com", "", ""))

    @override_settings(MAIL_MODE="live")
    def test_triage_ignore_moves_last(self):
        """The move comes after the save, so a failed save can't leave the email filed."""
        tech = User.objects.create(username="jordan", role=User.Role.TECH)
        record, mailbox = self.run_one(msg("support@digitalocean.com", "Droplet maintenance", "notice"))
        with mock.patch.object(MailMessage, "save", side_effect=RuntimeError("db")):
            with self.assertRaises(RuntimeError):
                processor.triage_ignore(record, mailbox, tech)
        self.assertEqual(mailbox.moves, [])

    @override_settings(MAIL_MODE="live")
    def test_always_on_a_triage_rule_switches_that_rule(self):
        tech = User.objects.create(username="jordan", role=User.Role.TECH)
        record, mailbox = self.run_one(msg("do-not-reply@proofpointessentials.com",
                                           "Proofpoint Essentials - Alert: Filter triggered", ""))
        self.assertEqual(record.rule.name, "Proofpoint filter alerts")
        processor.triage_ignore(record, mailbox, tech, always=True)
        self.assertEqual(MailRule.objects.get(name="Proofpoint filter alerts").action, MailRule.Action.FILE)
        self.assertFalse(MailRule.objects.filter(name__startswith="Ignore ").exists())
        digest, _ = self.run_one(msg("do-not-reply@proofpointessentials.com", "Proofpoint Essentials - Quarantine Digest", ""))
        self.assertEqual(digest.rule.name, "Proofpoint quarantine digest")

    @override_settings(MAIL_MODE="live")
    def test_triage_make_ticket(self):
        tech = User.objects.create(username="jordan", role=User.Role.TECH)
        record, mailbox = self.run_one(msg("vendor@example.com", "Contract renewal", "please sign"))
        ticket = processor.triage_make_ticket(record, mailbox, tech)
        self.assertEqual((ticket.created_by, record.state, record.decision), (tech, S.DONE, D.TICKET))
        self.assertEqual(mailbox.moves, [])

    @override_settings(MAIL_MODE="live", MAIL_TICKET_MAIL="immediately")
    def test_email_stays_in_the_inbox_when_its_ticket_rolls_back(self):
        """A move can't be undone, so it waits for the commit (review: Graph out of transactions)."""
        message = msg("pat.lee@example.com", "Mouse broken", "")
        mailbox = FakeMailbox([message])
        with self.captureOnCommitCallbacks(execute=True):
            with mock.patch.object(MailMessage, "save", side_effect=RuntimeError("database went away")):
                self.assertIsNone(processor.handle(message, mailbox, processor.process))
        self.assertEqual(mailbox.moves, [])
        self.assertFalse(Ticket.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            record = processor.handle(message, mailbox, processor.process)
        self.assertEqual(mailbox.moves, [(record.graph_id, "Completed")])  # filed once it's really done

    @override_settings(MAIL_MODE="live", MAIL_TICKET_MAIL="immediately")
    def test_failed_move_keeps_the_ticket(self):
        class BrokenMove(FakeMailbox):
            def move(self, graph_id, folder):
                raise RuntimeError("no folder")

        message = msg("pat.lee@example.com", "Mouse broken", "")
        record, _ = self.run_one(message, BrokenMove([message]))
        self.assertEqual(record.state, S.DONE)
        self.assertIsNotNone(record.ticket)
        self.assertIn("Not moved to Completed", record.detail)

    # --- a failed move is tried again, and only the move ---

    def poll_twice(self, messages, **second):
        """Poll while moves fail, then again once Graph is back. Returns the row, the second mailbox."""
        MailState.objects.create(pk=1, started_at=timezone.now() - timedelta(minutes=5))
        with self.captureOnCommitCallbacks(execute=True):
            [record] = processor.poll(Unavailable(messages))
        record.refresh_from_db()
        self.assertEqual((record.state, record.filed_at), (S.DONE, None))
        self.assertIn("Not moved to", record.detail)
        mailbox = FakeMailbox(messages)
        for name, value in second.items():
            setattr(mailbox, name, value)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(processor.poll(mailbox), [])  # nothing is processed twice
        record.refresh_from_db()
        return record, mailbox

    @override_settings(MAIL_MODE="live")
    def test_filed_mail_that_failed_to_move_is_moved_at_the_next_poll(self):
        bounce = msg("postmaster@example.org", "Undeliverable: hi")
        record, mailbox = self.poll_twice([bounce])
        self.assertEqual(record.decision, D.FILE)
        self.assertEqual(mailbox.moves, [(bounce["id"], "Completed")])
        self.assertIsNotNone(record.filed_at)
        self.assertEqual(record.detail, "")
        processor.poll(mailbox)
        self.assertEqual(len(mailbox.moves), 1)  # filed once
        self.assertFalse(Ticket.objects.exists())

    @override_settings(MAIL_MODE="live")
    def test_failed_move_retried_without_touching_mail_filed_by_hand_or_deleted(self):
        by_hand = msg("postmaster@example.org", "Undeliverable: one")
        deleted = msg("postmaster@example.org", "Undeliverable: two")
        MailState.objects.create(pk=1, started_at=timezone.now() - timedelta(minutes=5))
        with self.captureOnCommitCallbacks(execute=True):
            processor.poll(Unavailable([by_hand, deleted]))
        mailbox = FakeMailbox([by_hand, deleted])
        mailbox.filed_by_hand, mailbox.gone = {by_hand["id"]}, {deleted["id"]}
        processor.poll(mailbox)
        self.assertEqual(mailbox.moves, [])
        rows = {r.graph_id: r for r in MailMessage.objects.all()}
        self.assertEqual(rows[by_hand["id"]].detail, "Email was already filed.")
        self.assertEqual(rows[deleted["id"]].detail, "Email was gone.")
        self.assertTrue(all(r.filed_at for r in rows.values()))

    @override_settings(MAIL_MODE="live", MAIL_TICKET_MAIL="immediately")
    def test_ticket_mail_move_retried_without_a_second_ticket(self):
        message = msg("pat.lee@example.com", "Mouse broken", "it clicks twice")
        MailState.objects.create(pk=1, started_at=timezone.now() - timedelta(minutes=5))
        with self.captureOnCommitCallbacks(execute=True):
            [record] = processor.poll(Unavailable([message]))
        before = (Ticket.objects.count(), Comment.objects.count(), User.objects.count())
        mailbox = FakeMailbox([message])
        processor.poll(mailbox)
        processor.poll(mailbox)
        self.assertEqual((Ticket.objects.count(), Comment.objects.count(), User.objects.count()), before)
        self.assertEqual(before[0], 1)
        self.assertEqual(mailbox.moves, [(message["id"], "Completed")])
        record.refresh_from_db()
        self.assertIsNotNone(record.filed_at)

    @override_settings(MAIL_MODE="live")
    def test_on_close_ticket_mail_still_waits_for_the_close(self):
        message = msg("pat.lee@example.com", "Mouse broken", "it clicks twice")
        MailState.objects.create(pk=1, started_at=timezone.now() - timedelta(minutes=5))
        mailbox = FakeMailbox([message])
        processor.poll(mailbox)
        processor.poll(mailbox)
        self.assertEqual(mailbox.moves, [])  # open ticket: its email stays in the Inbox

    # --- poll loop ---

    @override_settings(MAIL_MODE="shadow")
    def test_poll_skips_old_mail_and_duplicates(self):
        MailState.objects.create(pk=1, started_at=timezone.now() - timedelta(minutes=5))
        old = msg("pat.lee@example.com", "Old", received=timezone.now() - timedelta(days=1))
        new = msg("pat.lee@example.com", "New")
        mailbox = FakeMailbox([old, new])
        self.assertEqual([r.subject for r in processor.poll(mailbox)], ["New"])
        self.assertEqual(processor.poll(mailbox), [])  # read-flag changes come back through delta
        self.assertEqual(MailState.get().delta_link, "delta-2")


class StaffDomainTests(TestCase):
    @override_settings(MAIL_INTERNAL_DOMAIN="example.com")
    def test_staff_get_an_account_outsiders_dont(self):
        self.assertEqual(processor.user_for("Pat.Lee@Example.com", "Pat Lee").email, "Pat.Lee@Example.com")
        self.assertIsNone(processor.user_for("someone@example.com.evil.net", "x"))

    @override_settings(MAIL_INTERNAL_DOMAIN="")
    def test_no_domain_means_no_accounts(self):
        self.assertIsNone(processor.user_for("pat.lee@example.com", "Pat Lee"))


class ParseTests(TestCase):
    def test_patterns(self):
        self.assertTrue(parse.matches("All Good", "Status - all good"))
        self.assertTrue(parse.matches("re:@example\\.com$", "a@example.com"))
        self.assertFalse(parse.matches("re:@example\\.com$", "a@example.com.evil.net"))
        self.assertFalse(parse.matches("re:([", "anything"))  # a broken regex never matches

    def test_subject_helpers(self):
        self.assertEqual(parse.ticket_number("RE: [#1234] Printer"), 1234)
        self.assertEqual(parse.clean_subject("RE: FW: [#12] Printer"), "Printer")
        self.assertEqual(parse.clean_subject("  "), "(no subject)")

    def test_html_fallback(self):
        m = {"body": {"contentType": "html", "content": "<p>Hi</p><style>x{}</style><div>there&nbsp;you</div>"}}
        self.assertEqual(parse.body_text(m), "Hi\nthere you")


@override_settings(MAIL_MODE="shadow", MAIL_MAILBOX=MAILBOX)
class ViewTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("jordan", password="x", role=User.Role.ADMIN, is_staff=True)
        self.client.force_login(self.tech)

    def test_pages_render(self):
        processor.process(msg("support@digitalocean.com", "Droplet", "x"), FakeMailbox())
        for name in ("mail_triage", "mail_log", "mail_rules"):
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)
        self.assertContains(self.client.get(reverse("mail_triage")), "Droplet")
        self.assertContains(self.client.get(reverse("mail_rules")), "Phish Alert reports")

    def test_shadow_always_ignore_adds_rule_without_mailbox(self):
        record = processor.process(msg("support@digitalocean.com", "Droplet", "x"), FakeMailbox())
        response = self.client.post(reverse("mail_triage_action", args=[record.pk]), {"action": "always"})
        self.assertEqual(response.status_code, 302)
        record.refresh_from_db()
        self.assertEqual(record.state, S.IGNORED)
        self.assertTrue(MailRule.objects.filter(name="Ignore support@digitalocean.com").exists())

    def test_techs_cant_add_rules_from_triage(self):
        record = processor.process(msg("support@digitalocean.com", "Droplet", "x"), FakeMailbox())
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))
        self.assertNotIn('value="always"', self.client.get(reverse("mail_triage")).content.decode())
        response = self.client.post(reverse("mail_triage_action", args=[record.pk]), {"action": "always"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(MailRule.objects.filter(name="Ignore support@digitalocean.com").exists())
        self.client.post(reverse("mail_triage_action", args=[record.pk]), {"action": "ignore"})
        record.refresh_from_db()
        self.assertEqual(record.state, S.IGNORED)  # handling Triage is still a tech's job

    def test_end_users_are_kept_out(self):
        user = User.objects.create_user("enduser", password="x")
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("mail_triage")).status_code, 403)
