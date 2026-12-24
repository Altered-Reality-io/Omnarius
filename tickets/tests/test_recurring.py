from datetime import date

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory.models import AssetType, Device
from tickets import recurring
from tickets.models import RecurringTicket, Ticket

TODAY = date(2026, 12, 3)


def ups(name, **kw):
    return Device.objects.create(hostname=name, asset_type=AssetType.objects.get(name="UPS"), **kw)


class ScheduleMathTests(TestCase):
    def schedule(self, starts_on, every=1, unit="month"):
        return RecurringTicket(summary="x", starts_on=starts_on, next_on=starts_on, every=every, unit=unit)

    def test_month_ends_dont_drift(self):
        s = self.schedule(date(2027, 1, 31))
        self.assertEqual([recurring.occurrence(s, n) for n in range(4)],
                         [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)])

    def test_next_after_skips_missed_dates(self):
        s = self.schedule(date(2026, 1, 15), every=3)
        self.assertEqual(recurring.next_after(s, TODAY), date(2027, 1, 15))
        self.assertEqual(recurring.first_on_or_after(s, date(2026, 10, 15)), date(2026, 10, 15))
        self.assertEqual(recurring.next_after(self.schedule(date(2027, 5, 1)), TODAY), date(2027, 5, 1))
        weekly = self.schedule(date(2026, 12, 1), unit="week")
        self.assertEqual(recurring.next_after(weekly, TODAY), date(2026, 12, 8))
        yearly = self.schedule(date(2024, 2, 29), unit="year")
        self.assertEqual(recurring.next_after(yearly, TODAY), date(2027, 2, 28))


class RunTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", display_name="Tech", role=User.Role.TECH)
        self.a, self.b = ups("UPS-A"), ups("UPS-B")
        self.s = RecurringTicket.objects.create(
            summary="Check UPS battery", description="Run a self-test.", every=3, unit="month",
            starts_on=TODAY, next_on=TODAY, assignee=self.tech, priority=Ticket.Priority.LOW)
        self.s.devices.set([self.a, self.b])

    def test_one_ticket_then_moves_on(self):
        [ticket] = recurring.run(TODAY)
        self.assertEqual((ticket.summary, ticket.source, ticket.assignee, ticket.priority, ticket.recurring),
                         ("Check UPS battery", Ticket.Source.SCHEDULE, self.tech, Ticket.Priority.LOW, self.s))
        self.assertEqual(set(ticket.devices.all()), {self.a, self.b})
        self.s.refresh_from_db()
        self.assertEqual(self.s.next_on, date(2027, 3, 3))
        self.assertEqual(recurring.run(TODAY), [])  # same day again: nothing

    def test_per_asset_and_skip_while_open(self):
        self.s.per_asset = True
        self.s.save()
        first = recurring.run(TODAY)
        self.assertEqual([t.summary for t in first], ["Check UPS battery: UPS-A", "Check UPS battery: UPS-B"])
        first[0].status = Ticket.Status.CLOSED
        first[0].save()
        later = recurring.run(date(2027, 3, 3))
        self.assertEqual([t.summary for t in later], ["Check UPS battery: UPS-A"])  # B's is still open

    def test_retired_assets_and_paused(self):
        Device.objects.filter(pk__in=[self.a.pk, self.b.pk]).update(retired=True)
        self.assertEqual(recurring.run(TODAY), [])
        self.s.refresh_from_db()
        self.assertEqual(self.s.next_on, date(2027, 3, 3))  # still moves on
        self.s.enabled = False
        self.s.next_on = TODAY
        self.s.save()
        self.assertEqual(recurring.run(TODAY), [])

    def test_no_assets_is_fine(self):
        self.s.devices.clear()
        [ticket] = recurring.run(TODAY)
        self.assertFalse(ticket.devices.exists())


class PageTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech", role=User.Role.TECH)
        self.client.force_login(self.tech)
        self.a, self.b = ups("UPS-A"), ups("UPS-B")

    def test_create_from_the_bulk_bar(self):
        response = self.client.post(reverse("device_bulk"), {"pick": [self.a.pk, self.b.pk], "action": "recurring"})
        page = self.client.get(response["Location"])
        self.assertContains(page, "UPS-A")
        self.client.post(response["Location"], {
            "summary": "Check UPS battery", "description": "", "priority": 2, "every": 3, "unit": "month",
            "starts_on": "2030-01-15", "skip_if_open": "on", "enabled": "on", "device": [self.a.pk, self.b.pk]})
        s = RecurringTicket.objects.get()
        self.assertEqual((s.next_on, s.created_by, set(s.devices.all())), (date(2030, 1, 15), self.tech, {self.a, self.b}))
        self.assertContains(self.client.get(reverse("recurring_list")), "Every 3 months")

    def test_asset_page_adds_to_a_schedule(self):
        s = RecurringTicket.objects.create(summary="Clean filters", starts_on=TODAY, next_on=TODAY)
        self.assertContains(self.client.get(reverse("device", args=[self.a.pk])), "Clean filters (every month)")
        self.client.post(reverse("recurring_add_device", args=[self.a.pk]), {"schedule": s.pk})
        self.assertEqual(list(s.devices.all()), [self.a])
        self.assertContains(self.client.get(reverse("device", args=[self.a.pk])), "Clean filters")

    def test_edit_untick_and_delete_keeps_tickets(self):
        s = RecurringTicket.objects.create(summary="Clean filters", starts_on=TODAY, next_on=TODAY,
                                          created_by=self.tech)
        s.devices.set([self.a, self.b])
        [ticket] = recurring.run(TODAY)
        self.client.post(reverse("recurring_edit", args=[s.pk]), {
            "summary": "Clean filters", "priority": 2, "every": 1, "unit": "month", "starts_on": TODAY.isoformat(),
            "enabled": "on", "device": [self.a.pk]})
        s.refresh_from_db()
        self.assertEqual(list(s.devices.all()), [self.a])
        self.assertGreater(s.next_on, TODAY)  # already ran today: not again
        self.client.post(reverse("recurring_delete", args=[s.pk]))
        ticket.refresh_from_db()
        self.assertIsNone(ticket.recurring)

    def test_end_users_cant(self):
        self.client.force_login(User.objects.create_user("avery", email="avery@example.com"))
        self.assertEqual(self.client.get(reverse("recurring_list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("recurring_new")).status_code, 403)
