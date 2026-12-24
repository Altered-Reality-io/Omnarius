from datetime import date, timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from inventory import reminders
from inventory.models import AssetType, CustomField, Device, Reminder
from tickets.models import Ticket

TODAY = date(2026, 12, 3)


def kind(name):
    return AssetType.objects.get(name=name)


@override_settings(WARRANTY_REMIND_DAYS=30)
class ReminderTests(TestCase):
    def setUp(self):
        self.avery = User.objects.create_user("avery", display_name="Avery Quinn", email="avery@example.com")
        self.pc = Device.objects.create(hostname="D-1", asset_type=kind("Desktop"), primary_user=self.avery,
                                        warranty_expires=TODAY + timedelta(days=20))
        self.later = Device.objects.create(hostname="D-2", asset_type=kind("Desktop"),
                                           warranty_expires=TODAY + timedelta(days=45))
        Device.objects.create(hostname="D-OLD", asset_type=kind("Desktop"), retired=True,
                              warranty_expires=TODAY + timedelta(days=5))  # retired: never

    def test_one_ticket_for_what_came_due_and_never_twice(self):
        ticket = reminders.run(TODAY)
        self.assertEqual((ticket.summary, ticket.source, ticket.requester, ticket.status),
                         ("Warranty ends Dec 23: D-1", Ticket.Source.REMINDER, None, Ticket.Status.OPEN))
        self.assertEqual(list(ticket.devices.all()), [self.pc])
        self.assertIn("D-1 (Desktop, Avery Quinn): Warranty ends Dec 23, 2026", ticket.description)
        self.assertIsNone(reminders.run(TODAY))  # same day again: nothing new
        # D-2 comes into its 30 days two weeks later; D-1 isn't repeated.
        ticket = reminders.run(TODAY + timedelta(days=15))
        self.assertEqual(list(ticket.devices.all()), [self.later])
        self.assertEqual(Reminder.objects.count(), 2)

    def test_several_at_once_share_a_ticket(self):
        self.later.warranty_expires = TODAY + timedelta(days=20)
        self.later.save()
        ticket = reminders.run(TODAY)
        self.assertEqual(ticket.summary, "Coming due: 2 assets (warranty ends)")
        self.assertEqual(ticket.devices.count(), 2)

    def test_a_renewed_warranty_gets_its_own_reminder(self):
        reminders.run(TODAY)
        self.pc.warranty_expires = date(2027, 12, 23)
        self.pc.save()
        self.assertIsNone(reminders.run(TODAY))
        self.assertIsNotNone(reminders.run(date(2027, 11, 25)))

    def test_past_dates_dont_open_tickets(self):
        self.pc.warranty_expires = TODAY - timedelta(days=1)
        self.pc.save()
        self.later.warranty_expires = None
        self.later.save()
        self.assertIsNone(reminders.run(TODAY))

    @override_settings(WARRANTY_REMIND_DAYS=0)
    def test_warranty_reminders_can_be_off(self):
        self.assertIsNone(reminders.run(TODAY))

    def test_date_fields_with_a_reminder(self):
        cf = CustomField.objects.create(name="Battery replace by", kind=CustomField.Kind.DATE, remind_days=60)
        cf.types.add(kind("UPS"))
        ups = Device.objects.create(hostname="UPS-1", asset_type=kind("UPS"), custom={cf.key: "2027-01-20"})
        Device.objects.create(hostname="PC-X", asset_type=kind("Desktop"), custom={cf.key: "2027-01-20"})  # not a UPS
        quiet = CustomField.objects.create(name="Bought refurb", kind=CustomField.Kind.DATE)  # no reminder
        ups.custom[quiet.key] = "2026-12-10"
        ups.save()
        ticket = reminders.run(TODAY)
        self.assertEqual(set(ticket.devices.values_list("hostname", flat=True)), {"D-1", "UPS-1"})
        self.assertIn("UPS-1 (UPS): Battery replace by Jan 20, 2027", ticket.description)
        self.assertNotIn("Bought refurb", ticket.description)

    def test_coming_due_page(self):
        tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.client.force_login(tech)
        reminders.run()
        page = self.client.get(reverse("coming_due"))
        self.assertEqual(page.status_code, 200)
        self.client.force_login(self.avery)
        self.assertEqual(self.client.get(reverse("coming_due")).status_code, 403)

    def test_page_lists_and_links_the_ticket(self):
        past, soon = reminders.coming_due(TODAY)
        self.assertEqual([i.device.hostname for i in soon], ["D-1", "D-2"])
        ticket = reminders.run(TODAY)
        past, soon = reminders.coming_due(TODAY)
        self.assertEqual(soon[0].reminder.ticket, ticket)
        self.assertIsNone(soon[1].reminder)


@override_settings(WARRANTY_REMIND_DAYS=30, HELPDESK_MAIL_MODE="off", MAIL_MODE="off")
class WorkerTests(TestCase):
    def test_worker_runs_the_jobs_without_mail(self):
        from django.utils import timezone
        Device.objects.create(hostname="D-1", warranty_expires=timezone.localdate() + timedelta(days=3))
        out = StringIO()
        call_command("worker", "--once", stdout=out, stderr=StringIO())
        self.assertIn("not polling mail: mail is off", out.getvalue())
        self.assertIn("reminder ticket #", out.getvalue())
        self.assertEqual(Ticket.objects.filter(source=Ticket.Source.REMINDER).count(), 1)

    def test_a_failing_job_is_logged_not_fatal(self):
        from config import jobs
        def broken():
            raise RuntimeError("nope")
        err = StringIO()
        original = jobs.JOBS
        jobs.JOBS = [broken] + original
        try:
            jobs.run_all(StringIO(), err)
        finally:
            jobs.JOBS = original
        self.assertIn("broken failed: RuntimeError: nope", err.getvalue())
