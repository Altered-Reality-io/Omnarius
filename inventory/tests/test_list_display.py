"""Assets list: the User column is the assigned person; whoever last signed in is only a hint."""
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from inventory.models import Device
from tickets.templatetags.helpdesk import is_stale, login_name


class ListDisplayTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))

    def test_login_name(self):
        self.assertEqual([login_name(x) for x in ("CORP\\pat", "pat@example.com", "pat", "")], ["pat", "pat", "pat", ""])

    def test_user_column_and_sort(self):
        pat = User.objects.create_user("pat", display_name="Pat Lee")
        Device.objects.create(hostname="ASSIGNED", primary_user=pat, current_user="CORP\\someone")
        Device.objects.create(hostname="LOGGED-IN", current_user="CORP\\aaron")
        page = self.client.get(reverse("devices") + "?sort=user")
        self.assertContains(page, "signed in: aaron")
        self.assertNotContains(page, "signed in: someone")  # assigned wins
        rows = [d.hostname for d in page.context["page"]]
        self.assertEqual(rows, ["ASSIGNED", "LOGGED-IN"])  # sorted by the assigned person, blanks last

    def test_long_gone_assets_show_a_date(self):
        old = timezone.now() - timedelta(days=4000)
        self.assertTrue(is_stale(old))
        self.assertFalse(is_stale(timezone.now()) or is_stale(None))
        Device.objects.create(hostname="ANCIENT", last_seen_at=old)
        self.assertContains(self.client.get(reverse("devices")), old.strftime("%b %Y"))
