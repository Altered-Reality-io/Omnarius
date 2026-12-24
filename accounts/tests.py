from django.test import TestCase
from django.urls import reverse

from .models import User


class SignatureTests(TestCase):
    def setUp(self):
        self.jordan = User.objects.create_user("jordan.smith", role=User.Role.TECH, first_name="Jordan",
                                             display_name="Jordan Smith")
        self.client.force_login(self.jordan)

    def test_default_is_thanks_and_first_name(self):
        self.assertEqual(self.jordan.signature, "Thanks,\nJordan")
        self.assertEqual(User(username="riley.o", display_name="Riley Finch").signature, "Thanks,\nRiley")

    def test_edit_and_clear(self):
        self.assertContains(self.client.get(reverse("settings")), "Thanks,<br>Jordan")
        self.client.post(reverse("settings"), {"signature": "Cheers,\nJordan <IT>", "first_name": "Jordan",
                                               "display_name": "Jordan Smith", "office_phone": "x1247"})
        self.jordan.refresh_from_db()
        self.assertEqual(self.jordan.signature, "Cheers,\nJordan <IT>")
        self.assertContains(self.client.get(reverse("settings")), "Cheers,<br>Jordan &lt;IT&gt;")
        self.client.post(reverse("settings"), {"signature": "  ", "first_name": "Jordan"})
        self.jordan.refresh_from_db()
        self.assertEqual(self.jordan.signature, "Thanks,\nJordan")

    def test_profile_fields_save(self):
        self.client.post(reverse("settings"), {"display_name": "G. Smith", "first_name": "Jordan", "last_name": "Smith",
                                               "office_phone": "555-0123 x1247", "cell_phone": ""})
        self.jordan.refresh_from_db()
        self.assertEqual((self.jordan.display_name, self.jordan.last_name, self.jordan.office_phone),
                         ("G. Smith", "Smith", "555-0123 x1247"))

    def test_end_users_cannot_open_it(self):
        self.client.force_login(User.objects.create_user("enduser"))
        self.assertEqual(self.client.get(reverse("settings")).status_code, 403)


class CreateSuperuserTests(TestCase):
    def test_superuser_is_an_admin_and_sees_the_tech_ui(self):
        user = User.objects.create_superuser("root", "root@example.com", "pw")
        self.assertEqual(user.role, User.Role.ADMIN)
        self.client.force_login(user)
        self.assertEqual(self.client.get("/").status_code, 200)


class AdminSplitTests(TestCase):
    """Admins run the risky, hard-to-undo things; techs do the day-to-day (S6 in the
    2026-12-03 review)."""

    def setUp(self):
        from agents.models import Agent, BlockedAgent
        from inventory.models import Device
        from tickets.models import Ticket

        self.tech = User.objects.create_user("tech", role=User.Role.TECH, is_staff=True)
        self.admin = User.objects.create_user("boss", role=User.Role.ADMIN, is_staff=True)
        self.ticket = Ticket.objects.create(summary="Keep me")
        self.device = Device.objects.create(hostname="PC-01")
        self.pending = Agent.objects.create(uid="P-1", kind=Agent.Kind.NATIVE, status=Agent.Status.PENDING)
        self.live = Agent.objects.create(uid="L-1", kind=Agent.Kind.NATIVE, status=Agent.Status.APPROVED,
                                         device=self.device)
        self.blocked = BlockedAgent.objects.create(uid="B-1", hostname="PC-BAD")
        self.Agent, self.BlockedAgent, self.Device, self.Ticket = Agent, BlockedAgent, Device, Ticket

    def test_is_admin(self):
        self.assertTrue(self.admin.is_admin)
        self.assertFalse(self.tech.is_admin)
        self.assertFalse(User(role=User.Role.END_USER).is_admin)
        self.assertFalse(User(role=User.Role.ADMIN, is_active=False).is_admin)

    def test_techs_are_refused_and_nothing_changes(self):
        self.client.force_login(self.tech)
        refused = [
            ("get", reverse("vault"), {}),
            ("post", reverse("vault"), {"action": "create", "new": "x" * 20, "confirm": "x" * 20}),
            ("post", reverse("ticket_delete", args=[self.ticket.pk]), {}),
            ("post", reverse("device_delete", args=[self.device.pk]), {"confirm": "PC-01"}),
            ("post", reverse("agent_action", args=[self.pending.pk]), {"action": "approve", "device": "new"}),
            ("post", reverse("agent_action", args=[self.pending.pk]), {"action": "reject"}),
            ("post", reverse("agent_action", args=[self.live.pk]), {"action": "revoke"}),
            ("post", reverse("agent_action", args=[self.live.pk]), {"action": "block"}),
            ("post", reverse("agent_action", args=[self.live.pk]), {"action": "delete"}),
            ("post", reverse("agents_uninstall_both"), {"agent": self.live.pk}),
            ("post", reverse("agent_unblock", args=[self.blocked.pk]), {}),
        ]
        for method, url, data in refused:
            with self.subTest(url=url, data=data):
                self.assertEqual(getattr(self.client, method)(url, data).status_code, 403)
        self.assertContains(self.client.get(reverse("vault")), "for admins", status_code=403)
        self.assertTrue(self.Ticket.objects.filter(pk=self.ticket.pk).exists())
        self.assertTrue(self.Device.objects.filter(pk=self.device.pk).exists())
        self.pending.refresh_from_db()
        self.live.refresh_from_db()
        self.assertEqual(self.pending.status, self.Agent.Status.PENDING)
        self.assertEqual(self.live.status, self.Agent.Status.APPROVED)
        self.assertTrue(self.BlockedAgent.objects.filter(pk=self.blocked.pk).exists())

    def test_techs_keep_the_day_to_day(self):
        self.client.force_login(self.tech)
        response = self.client.post(reverse("agent_action", args=[self.live.pk]), {"action": "scan"})
        self.assertEqual(response.status_code, 302)
        for url in (reverse("ticket", args=[self.ticket.pk]), reverse("device", args=[self.device.pk]),
                    reverse("device_edit", args=[self.device.pk]), reverse("agents")):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_techs_dont_see_admin_buttons(self):
        self.client.force_login(self.tech)
        ticket = self.client.get(reverse("ticket", args=[self.ticket.pk])).content.decode()
        self.assertNotIn("Delete ticket", ticket)
        self.assertNotIn("BitLocker vault", ticket)
        self.assertNotIn(reverse("admin:index"), ticket)
        self.assertNotIn("Delete asset", self.client.get(reverse("device_edit", args=[self.device.pk])).content.decode())
        agents = self.client.get(reverse("agents")).content.decode()
        self.assertIn("Scan now", agents)
        for hidden in ('value="approve"', 'value="revoke"', 'value="delete"', "Unblock"):
            self.assertNotIn(hidden, agents)
        self.assertIn("waiting for an admin", agents)

    def test_admins_see_and_can_use_them(self):
        self.client.force_login(self.admin)
        ticket = self.client.get(reverse("ticket", args=[self.ticket.pk])).content.decode()
        self.assertIn("Delete ticket", ticket)
        self.assertIn("BitLocker vault", ticket)
        self.assertEqual(self.client.get(reverse("vault")).status_code, 200)
        agents = self.client.get(reverse("agents")).content.decode()
        for shown in ('value="approve"', 'value="revoke"', "Unblock"):
            self.assertIn(shown, agents)
        self.client.post(reverse("agent_action", args=[self.live.pk]), {"action": "revoke"})
        self.live.refresh_from_db()
        self.assertEqual(self.live.status, self.Agent.Status.REVOKED)
        self.client.post(reverse("ticket_delete", args=[self.ticket.pk]))
        self.assertFalse(self.Ticket.objects.filter(pk=self.ticket.pk).exists())

    def test_django_admin_is_for_admins(self):
        self.client.force_login(self.tech)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 302)  # to the admin login
        self.assertEqual(self.client.get(reverse("admin:accounts_user_changelist")).status_code, 302)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 200)


class LoginThrottleTests(TestCase):
    URL = reverse("login")

    def setUp(self):
        from accounts.models import User
        self.user = User.objects.create_user("tech1", password="right-pass-123", role=User.Role.TECH)

    def attempt(self, password, username="tech1", ip="10.0.0.5"):
        return self.client.post(self.URL, {"username": username, "password": password}, REMOTE_ADDR=ip)

    def test_locked_after_five_wrong_even_with_the_right_password(self):
        from accounts.throttle import LIMITS
        with self.assertLogs("accounts.throttle", "WARNING"):
            for _ in range(LIMITS["pair"]):
                self.assertContains(self.attempt("wrong"), "didn't match")
        response = self.attempt("right-pass-123")
        self.assertContains(response, "Too many failed sign-ins")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_another_machine_can_still_sign_in(self):
        from accounts.throttle import LIMITS
        for _ in range(LIMITS["pair"]):
            self.attempt("wrong", ip="10.0.0.66")  # someone else guessing
        self.assertEqual(self.attempt("right-pass-123", ip="10.0.0.5").status_code, 302)

    def test_one_ip_guessing_many_names_is_stopped(self):
        from accounts.throttle import LIMITS
        for n in range(LIMITS["ip"]):
            self.attempt("wrong", username=f"user{n}")
        self.assertContains(self.attempt("right-pass-123"), "Too many failed sign-ins")

    def test_window_runs_out(self):
        from datetime import timedelta

        from django.utils import timezone

        from accounts.models import LoginFailure
        from accounts.throttle import LIMITS, WINDOW
        for _ in range(LIMITS["pair"]):
            self.attempt("wrong")
        LoginFailure.objects.update(window_start=timezone.now() - WINDOW - timedelta(seconds=1))
        self.assertEqual(self.attempt("right-pass-123").status_code, 302)

    def test_success_clears_the_pair(self):
        from accounts.models import LoginFailure
        self.attempt("wrong")
        self.attempt("right-pass-123")
        self.assertFalse(LoginFailure.objects.filter(key__startswith="pair:").exists())

    def test_django_admin_login_is_ours(self):
        """Its own sign-in page would skip the two-factor code: it sends you to ours."""
        response = self.client.post("/admin/login/?next=/admin/users/", {"username": "tech1", "password": "x"})
        self.assertRedirects(response, "/login/?next=/admin/users/", fetch_redirect_response=False)
        response = self.client.get("/admin/", follow=True)
        self.assertEqual(response.redirect_chain[-1][0], "/login/?next=/admin/")


class ContentSecurityPolicyTests(TestCase):
    def test_pages_forbid_inline_script(self):
        policy = self.client.get(reverse("login"))["Content-Security-Policy"]
        script = next(part for part in policy.split(";") if part.strip().startswith("script-src"))
        self.assertEqual(script.split(), ["script-src", "'self'"])
        self.assertIn("frame-ancestors 'none'", policy)

    def test_no_template_has_inline_script_or_handlers(self):
        # The CSP would block them; use a static file and data- attributes (see static/app.js).
        import re
        from pathlib import Path

        from django.conf import settings
        inline_script = re.compile(r"<script(?![^>]*\bsrc=)(?![^>]*type=\"application/json\")[^>]*>", re.I)
        handler = re.compile(r"\son[a-z]+=", re.I)
        found = []
        for path in Path(settings.BASE_DIR).glob("**/templates/**/*.html"):
            if ".venv" in path.parts:
                continue
            text = path.read_text()
            for pattern in (inline_script, handler):
                found += [f"{path}: {m.group(0)}" for m in pattern.finditer(text)]
        self.assertEqual(found, [])


class LoginThrottleReviewTests(TestCase):
    """From the agy + codex review of d66bad5."""

    def setUp(self):
        self.user = User.objects.create_user("tech1", password="right-pass-123", role=User.Role.TECH)

    def attempt(self, password, username="tech1", ip="10.0.0.5", **extra):
        return self.client.post(reverse("login"), {"username": username, "password": password}, REMOTE_ADDR=ip, **extra)

    def test_guessing_from_many_machines_alerts_but_never_locks_the_account(self):
        from accounts.throttle import ALERT_USER_FAILURES
        from tickets.models import Ticket
        with self.assertLogs("accounts.throttle", "WARNING"):
            for n in range(ALERT_USER_FAILURES + 5):
                self.attempt("wrong", ip=f"10.0.1.{n}")
        self.assertEqual(Ticket.objects.filter(source=Ticket.Source.SECURITY).count(), 1)
        self.assertEqual(self.attempt("right-pass-123", ip="10.0.0.5").status_code, 302)  # still signs in

    def test_unicode_spelling_counts_as_the_same_name(self):
        from accounts.throttle import LIMITS
        for _ in range(LIMITS["pair"]):
            self.attempt("wrong", username="ｔｅｃｈ1")  # fullwidth: Django normalises it to tech1
        self.assertContains(self.attempt("right-pass-123"), "Too many failed sign-ins")

    def test_the_proxys_own_entry_is_used(self):
        from accounts.throttle import LIMITS
        for n in range(LIMITS["pair"]):  # a made-up first entry each time doesn't help
            self.attempt("wrong", HTTP_X_FORWARDED_FOR=f"1.2.3.{n}, 10.0.0.9")
        self.assertContains(self.attempt("right-pass-123", HTTP_X_FORWARDED_FOR="10.0.0.9"), "Too many failed")
