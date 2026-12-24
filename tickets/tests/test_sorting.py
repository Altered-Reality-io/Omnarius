"""Click-to-sort on the paged lists: ticket queue and devices sort in the database."""
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory.models import Device
from tickets.models import Ticket


class SortTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.jordan = User.objects.create_user("jordan", role=User.Role.TECH, first_name="Jordan")
        cls.avery = User.objects.create_user("avery", role=User.Role.TECH, first_name="Avery")
        cls.b = Ticket.objects.create(summary="beta", assignee=cls.jordan, status=Ticket.Status.WAITING)
        cls.a = Ticket.objects.create(summary="Alpha", assignee=cls.avery)
        cls.c = Ticket.objects.create(summary="charlie")  # unassigned

    def setUp(self):
        self.client.force_login(self.jordan)

    def ids(self, **params):
        page = self.client.get(reverse("queue"), {"view": "all", **params}).context["page"]
        return [t.pk for t in page]

    def test_ticket_columns_sort_both_ways_with_blanks_last(self):
        self.assertEqual(self.ids(sort="summary"), [self.a.pk, self.b.pk, self.c.pk])
        self.assertEqual(self.ids(sort="-summary"), [self.c.pk, self.b.pk, self.a.pk])
        self.assertEqual(self.ids(sort="assignee"), [self.a.pk, self.b.pk, self.c.pk])
        self.assertEqual(self.ids(sort="-assignee"), [self.b.pk, self.a.pk, self.c.pk])
        self.assertEqual(self.ids(sort="status")[-1], self.b.pk)  # open before waiting
        self.assertEqual(self.ids(sort="-id"), [self.c.pk, self.a.pk, self.b.pk])

    def test_old_and_bad_sort_values(self):
        self.assertEqual(self.ids(sort="oldest"), [self.b.pk, self.a.pk, self.c.pk])
        self.assertEqual(self.ids(sort="created"), [self.c.pk, self.a.pk, self.b.pk])
        self.assertEqual(self.ids(sort="nonsense"), self.ids())

    def test_header_link_reverses_the_current_sort(self):
        html = self.client.get(reverse("queue"), {"view": "all", "sort": "summary", "page": "1"}).content.decode()
        self.assertIn('class="sorter sorted asc"', html)
        self.assertIn("sort=-summary", html)
        self.assertNotIn("page=1&amp;sort=-summary", html)  # back to page 1

    def test_device_columns(self):
        Device.objects.create(hostname="zed", serial_number="")
        Device.objects.create(hostname="Able", serial_number="S2")
        Device.objects.create(hostname="mid", serial_number="S1")

        def names(sort):
            page = self.client.get(reverse("devices"), {"sort": sort}).context["page"]
            return [d.hostname for d in page]
        self.assertEqual(names("hostname"), ["Able", "mid", "zed"])
        self.assertEqual(names("-hostname"), ["zed", "mid", "Able"])
        self.assertEqual(names("serial"), ["mid", "Able", "zed"])
        self.assertEqual(names("-serial"), ["Able", "mid", "zed"])  # blank serial still last
