"""Fixes from the 2026-12-15 outside reviews (agy + codex)."""
import sqlite3
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from agents.models import Agent
from config.ids import id_list, is_id
from inventory import assets
from inventory.models import CustomField, Device, DeviceNote, SoftwareInstall, Software
from reports.definitions import agent_rollout
from reports.templatetags.reports import highlight
from tickets import recurring, services, views as ticket_views
from tickets.models import RecurringTicket, Ticket
from tickets.templatetags.helpdesk import ticket_links


class TicketLinksTests(TestCase):
    def test_non_ascii_digits_are_left_alone_not_a_500(self):
        self.assertEqual(ticket_links("Renamed from “Order #１２３”"), "Renamed from “Order #１２３”")
        t = Ticket.objects.create(summary="Order #１２３")
        tech = User.objects.create_user("tech", role=User.Role.TECH)
        services.add_subticket(t, tech, summary="Order #١٢٣")
        self.client.force_login(tech)
        self.assertEqual(self.client.get(f"/tickets/{t.pk}/").status_code, 200)

    def test_only_real_references(self):
        self.assertEqual(ticket_links("#0, a#12, O'Brien's #7"),
                         '#0, a#12, O&#x27;Brien&#x27;s <a class="link" href="/tickets/7/">#7</a>')


class IdTests(TestCase):
    def test_is_id(self):
        self.assertEqual([is_id(v) for v in ("12", "²", "0", "-1", "99999999999999999999", "", "1 ")],
                         [True, False, False, False, False, False, False])
        self.assertEqual(id_list(["1", "²", "2", "3"], 2), ["1", "2"])

    def test_odd_ids_are_ignored_not_500(self):
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))
        self.assertEqual(self.client.get("/inventory/labels/", {"device": "²"}).status_code, 200)
        self.assertEqual(self.client.get("/inventory/new/", {"copy": "99999999999999999999"}).status_code, 200)
        self.assertEqual(self.client.get("/tickets/new/", {"parent": "²"}).status_code, 200)


class HighlightTests(TestCase):
    def test_words_with_html_characters_highlight(self):
        self.assertEqual(highlight("AT&T fiber\nO'Brien's <laptop>", ["at&t", "o'brien"]),
                         "<mark>AT&amp;T</mark> fiber<br><mark>O&#x27;Brien</mark>&#x27;s &lt;laptop&gt;")

    def test_no_words_is_just_escaped_text(self):
        self.assertEqual(highlight("a < b\r\nc", None), "a &lt; b<br>c")


class RecurringFixTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.client.force_login(self.tech)
        self.today = timezone.localdate()

    def post(self, s, **extra):
        return self.client.post(reverse("recurring_edit", args=[s.pk]), {
            "summary": s.summary, "priority": 2, "every": 1, "unit": "month",
            "starts_on": s.starts_on.isoformat(), "enabled": "on", **extra})

    def test_edit_works_from_the_current_run_not_the_one_it_loaded(self):
        s = RecurringTicket.objects.create(summary="UPS", starts_on=self.today, next_on=self.today, created_by=self.tech)
        stale = RecurringTicket.objects.get(pk=s.pk)  # what the edit page had loaded
        recurring.run(self.today)  # the worker runs in between
        with mock.patch("tickets.views.get_object_or_404", return_value=stale):
            self.post(s)
        s.refresh_from_db()
        self.assertIsNotNone(s.last_run_at)
        self.assertGreater(s.next_on, self.today)  # not due again today: no duplicate
        self.assertEqual(recurring.run(self.today), [])

    def test_too_many_assets_is_refused_not_trimmed(self):
        s = RecurringTicket.objects.create(summary="UPS", starts_on=self.today, next_on=self.today, created_by=self.tech)
        devices = [Device.objects.create(hostname=f"PC{i}") for i in range(4)]
        s.devices.set(devices)
        with mock.patch.object(ticket_views, "RECURRING_DEVICES_MAX", 3):
            response = self.post(s, summary="Renamed", device=[d.pk for d in devices])
            self.assertContains(response, "Nothing was saved")
            s.refresh_from_db()
            self.assertEqual((s.summary, s.devices.count()), ("UPS", 4))
            extra = Device.objects.create(hostname="PC9")
            self.client.post(reverse("recurring_add_device", args=[extra.pk]), {"schedule": s.pk})
            self.assertEqual(s.devices.count(), 4)

    def test_a_tech_who_left_gets_no_new_tickets(self):
        gone = User.objects.create_user("gone", role=User.Role.TECH, is_active=False)
        s = RecurringTicket.objects.create(summary="UPS", starts_on=date(2026, 1, 1), next_on=date(2026, 1, 1),
                                           assignee=gone)
        [ticket] = recurring.run(date(2026, 1, 1))
        self.assertIsNone(ticket.assignee)
        self.assertEqual(s.assignee, gone)  # the schedule itself is left for a tech to fix


class NewTicketKeepsChoicesTests(TestCase):
    def test_refused_upload_keeps_priority_and_assignee(self):
        tech = User.objects.create_user("tech", role=User.Role.TECH)
        other = User.objects.create_user("other", role=User.Role.TECH)
        self.client.force_login(tech)
        from django.core.files.uploadedfile import SimpleUploadedFile
        with mock.patch.object(services, "MAX_UPLOAD_BYTES", 2):
            html = self.client.post("/tickets/new/", {"summary": "x", "priority": "3", "assignee": str(other.pk),
                                                      "files": [SimpleUploadedFile("big.bin", b"12345")]}).content.decode()
        self.assertIn('<option value="3" selected>', html)
        self.assertIn(f'<option value="{other.pk}" selected>', html)
        self.assertNotIn('<option value="me" selected>', html)


class CopyFixTests(TestCase):
    def test_retired_dropdown_value_is_not_copied(self):
        cf = CustomField.objects.create(name="Lease", kind=CustomField.Kind.CHOICE, choices="Owned\nLeased")
        device = Device.objects.create(hostname="PC1", custom={cf.key: "Rented"})
        self.assertNotIn(cf.key, assets.copy_of(device).custom)
        device.custom = {cf.key: "Leased"}
        self.assertEqual(assets.copy_of(device).custom, {cf.key: "Leased"})


class RolloutFixTests(TestCase):
    def test_only_an_approved_helpdesk_agent_answers_spiceworks_in_programs(self):
        device = Device.objects.create(hostname="PC1", os_name="Windows 11", last_seen_at=timezone.now())
        Agent.objects.create(uid="N1", kind=Agent.Kind.NATIVE, status=Agent.Status.PENDING, device=device,
                             last_contact_at=timezone.now(), last_report_at=timezone.now())
        SoftwareInstall.objects.create(device=device, software=Software.objects.create(name="Spiceworks Agent"))
        [row] = agent_rollout({})
        self.assertEqual(row["sw_installed"], "—")
        Agent.objects.create(uid="N0", kind=Agent.Kind.NATIVE, status=Agent.Status.APPROVED, device=device,
                             last_contact_at=timezone.now() - timedelta(days=1), last_report_at=timezone.now())
        [row] = agent_rollout({})
        self.assertEqual(row["sw_installed"], "Yes")


class ImportFullNotesTests(TestCase):
    def test_long_log_is_imported_in_full(self):
        path = Path(tempfile.mkdtemp()) / "sw.db"
        db = sqlite3.connect(path)
        db.executescript("""CREATE TABLE notes (id INTEGER, user_id INTEGER, created_at TEXT, body TEXT,
                            noteable_id INTEGER, noteable_type TEXT, updated_at TEXT);""")
        db.execute("INSERT INTO notes VALUES (1, 7, '2020-01-02 03:04:05', ?, 5, 'Device', 'garbage')",
                   ["x" * (DeviceNote.MAX_LENGTH + 500)])
        db.commit()
        db.close()
        Device.objects.create(hostname="COPIER", spiceworks_id=5)
        call_command("import_spiceworks", str(path), "--notes-only", stdout=open("/dev/null", "w"))
        note = DeviceNote.objects.get(spiceworks_id=1)
        self.assertEqual(len(note.text), DeviceNote.MAX_LENGTH + 500)
        self.assertEqual(note.at.year, 2020)  # bad updated_at: falls back to created_at
