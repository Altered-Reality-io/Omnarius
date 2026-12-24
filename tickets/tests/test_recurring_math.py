"""next_after works the date out instead of counting up to it (review: a schedule started
long ago looped for every step since), and gives the same dates the old count did."""
from datetime import date, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from tickets.forms import RecurringForm
from tickets.models import RecurringTicket
from tickets.recurring import next_after, occurrence

U = RecurringTicket.Unit


def counted(schedule, day):
    if schedule.starts_on > day:
        return schedule.starts_on
    n = 1
    while (d := occurrence(schedule, n)) <= day:
        n += 1
    return d


class NextAfterTests(SimpleTestCase):
    def test_same_as_counting(self):
        starts = [date(2024, 1, 31), date(2024, 2, 29), date(2023, 3, 15), date(2025, 12, 31), date(2024, 8, 30)]
        days = [date(2024, 1, 30), date(2024, 1, 31), date(2024, 2, 28), date(2024, 2, 29), date(2025, 2, 28),
                date(2025, 3, 1), date(2026, 12, 30), date(2026, 12, 31), date(2028, 2, 29), date(2031, 6, 15)]
        for unit in U.values:
            for every in (1, 2, 3, 7, 12):
                for start in starts:
                    s = SimpleNamespace(starts_on=start, every=every, unit=unit)
                    for day in days:
                        with self.subTest(unit=unit, every=every, start=start, day=day):
                            self.assertEqual(next_after(s, day), counted(s, day))

    def test_long_ago_is_quick(self):
        s = SimpleNamespace(starts_on=date(1, 1, 1), every=1, unit=U.DAY)
        self.assertEqual(next_after(s, date(9999, 12, 30)), date(9999, 12, 31))


class StartsOnRangeTests(TestCase):
    def form(self, starts_on):
        return RecurringForm(data={"summary": "x", "priority": 2, "every": 1, "unit": "day",
                                   "starts_on": starts_on.isoformat(), "skip_if_open": "on", "enabled": "on"})

    def test_range(self):
        today = timezone.localdate()
        self.assertNotIn("starts_on", self.form(today).errors)
        self.assertIn("starts_on", self.form(today - timedelta(days=4000)).errors)
        self.assertIn("starts_on", self.form(today + timedelta(days=4000)).errors)


class OldScheduleTests(TestCase):
    def test_an_old_schedule_can_still_be_edited(self):
        old = timezone.localdate() - timedelta(days=4000)
        schedule = RecurringTicket.objects.create(summary="x", starts_on=old, next_on=old)
        form = RecurringForm(instance=schedule, data={"summary": "y", "priority": 2, "every": 1, "unit": "day",
                                                     "starts_on": old.isoformat(), "enabled": "on"})
        self.assertNotIn("starts_on", form.errors)
