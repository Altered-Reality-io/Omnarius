"""Security review 2026-12-22: the custom report builder takes JSON from the browser."""

from django.test import TestCase

from reports import custom


class LimitTests(TestCase):
    def run_filters(self, filters, source="tickets"):
        return custom.run({"source": source, "filters": filters})

    def test_filter_count_is_capped(self):
        spec = custom.clean_spec({"filters": [{"field": "summary", "op": "contains", "value": "x"}] * 500})
        self.assertEqual(len(spec["filters"]), custom.MAX_FILTERS)

    def test_odd_values_do_not_fail(self):
        for f in (
            {"field": "created", "op": "last_days", "value": "99999999999"},
            {"field": "created", "op": "older_days", "value": "-5"},
            {"field": "priority", "op": "is", "value": "not-a-priority"},
            {"field": "assignee", "op": "is", "value": "abc"},
            {"field": ["summary"], "op": "contains", "value": "x"},
        ):
            with self.subTest(f=f):
                self.run_filters([f])
        self.run_filters([{"field": "memory_gb", "op": "gt", "value": "inf"},
                          {"field": "memory_gb", "op": "eq", "value": "nan"}], source="devices")
        custom.clean_spec({"source": ["tickets"], "filters": "x", "columns": {"a": 1}, "sort": ["x"]})

    def test_a_real_choice_still_filters(self):
        from tickets.models import Ticket
        Ticket.objects.create(summary="hi", source="web", priority=Ticket.Priority.HIGH)
        _, rows, _ = self.run_filters([{"field": "priority", "op": "is", "value": str(Ticket.Priority.HIGH)}])
        self.assertEqual(len(rows), 1)
