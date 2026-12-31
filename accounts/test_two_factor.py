"""Two-factor sign-in with an authenticator app (accounts.twofactor)."""
import base64
import time
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts import twofactor
from accounts.models import RecoveryCode, TwoFactor, User
from tickets.models import Ticket

PASSWORD = "right-pass-123"


def now_code(user, offset=0):
    two_factor = TwoFactor.objects.get(user=user)
    return twofactor.code_at(twofactor.secret_of(two_factor), int(time.time() // twofactor.STEP) + offset)


class CodeTests(TestCase):
    def test_rfc_6238_vectors(self):
        secret = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual(twofactor.code_at(secret, 59 // 30), "287082")
        self.assertEqual(twofactor.code_at(secret, 1111111109 // 30), "081804")
        self.assertEqual(twofactor.code_at(secret, 2000000000 // 30), "279037")

    def test_secret_is_not_stored_readable(self):
        user = User.objects.create_user("a", role=User.Role.ADMIN)
        two_factor = twofactor.start(user)
        secret = twofactor.secret_of(two_factor)
        self.assertEqual(len(secret), 32)
        self.assertNotIn(secret, str(TwoFactor.objects.get(pk=two_factor.pk).secret))


@override_settings(TWO_FACTOR_REQUIRED="admins")
class TwoFactorTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("boss", password=PASSWORD, role=User.Role.ADMIN, is_staff=True,
                                              is_superuser=True)
        self.tech = User.objects.create_user("tech1", password=PASSWORD, role=User.Role.TECH)

    def enrol(self, user, client=None):
        client = client or self.client
        client.force_login(user)
        client.get(reverse("two_factor"))
        response = client.post(reverse("two_factor"), {"action": "confirm", "code": now_code(user)})
        return response.context["codes"]

    def sign_in(self, user, client=None, next_url=""):
        client = client or self.client
        url = reverse("login") + (f"?next={next_url}" if next_url else "")
        return client.post(url, {"username": user.username, "password": PASSWORD})

    # --- required: set it up first ---

    def test_admin_must_set_it_up_tech_need_not(self):
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get("/"), reverse("two_factor"), fetch_redirect_response=False)
        page = self.client.get(reverse("two_factor"))
        self.assertContains(page, "Required for your account")
        self.assertContains(page, "<svg")
        self.client.force_login(self.tech)
        self.assertEqual(self.client.get(reverse("settings")).status_code, 200)

    def test_setup_turns_it_on_and_gives_recovery_codes(self):
        codes = self.enrol(self.admin)
        self.assertEqual(len(codes), 10)
        self.assertEqual(RecoveryCode.objects.filter(user=self.admin).count(), 10)
        self.assertEqual(self.client.get(reverse("settings")).status_code, 200)  # this browser carries on

    def test_a_wrong_code_does_not_turn_it_on(self):
        self.client.force_login(self.admin)
        self.client.get(reverse("two_factor"))
        response = self.client.post(reverse("two_factor"), {"action": "confirm", "code": "000000"})
        self.assertContains(response, "That code didn")
        self.assertFalse(twofactor.enrolled(self.admin))

    def test_other_browsers_are_signed_out(self):
        other = Client()
        other.force_login(self.admin)
        self.enrol(self.admin)
        self.assertRedirects(other.get(reverse("settings")), "/login/?next=/settings/", fetch_redirect_response=False)

    # --- signing in ---

    def test_sign_in_asks_for_the_code(self):
        self.enrol(self.admin)
        self.client.logout()
        response = self.sign_in(self.admin, next_url="/settings/")
        self.assertRedirects(response, reverse("login_code"), fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/settings/"), "/login/?next=/settings/", fetch_redirect_response=False)
        self.assertContains(self.client.post(reverse("login_code"), {"code": "123456"}), "That code didn")
        response = self.client.post(reverse("login_code"), {"code": now_code(self.admin, 1)})
        self.assertRedirects(response, "/settings/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/settings/").status_code, 200)

    def test_a_code_works_once(self):
        # Hold the clock still: crossing into the next 30-second step mid-test would make
        # now_code() a new, valid code, and the second sign-in would rightly work.
        with mock.patch("time.time", return_value=time.time()):
            self.enrol(self.admin)  # used the current code
            self.client.logout()
            self.sign_in(self.admin)
            self.assertContains(self.client.post(reverse("login_code"), {"code": now_code(self.admin)}),
                                "That code didn")

    def test_recovery_code_works_once(self):
        codes = self.enrol(self.admin)
        for expected in (302, 200):
            self.client.logout()
            self.sign_in(self.admin)
            response = self.client.post(reverse("login_code"), {"code": codes[0].lower().replace("-", " ")})
            self.assertEqual(response.status_code, expected)

    def test_wrong_codes_are_limited_and_the_admins_told(self):
        from accounts.throttle import CODE_LIMIT
        self.enrol(self.admin)
        self.client.logout()
        self.sign_in(self.admin)
        with self.assertLogs("accounts.throttle", "WARNING"):
            for _ in range(CODE_LIMIT):
                self.client.post(reverse("login_code"), {"code": "000000"})
        response = self.client.post(reverse("login_code"), {"code": now_code(self.admin, 1)})
        self.assertContains(response, "Too many wrong codes")
        self.assertEqual(Ticket.objects.filter(source=Ticket.Source.SECURITY).count(), 1)

    def test_the_code_step_runs_out(self):
        self.enrol(self.admin)
        self.client.logout()
        self.sign_in(self.admin)
        with mock.patch("accounts.views.time.time", return_value=time.time() + 600):
            self.assertRedirects(self.client.get(reverse("login_code")), reverse("login"), fetch_redirect_response=False)

    def test_code_step_needs_the_password_first(self):
        self.assertRedirects(self.client.get(reverse("login_code")), reverse("login"), fetch_redirect_response=False)

    # --- turning off, resets ---

    def test_required_cannot_be_turned_off_optional_can(self):
        self.enrol(self.admin)
        response = self.client.post(reverse("two_factor"), {"action": "off", "code": now_code(self.admin, 1)})
        self.assertContains(response, "can't be turned off")
        self.assertTrue(twofactor.enrolled(self.admin))
        self.enrol(self.tech)
        self.client.post(reverse("two_factor"), {"action": "off", "code": now_code(self.tech, 1)})
        self.assertFalse(twofactor.enrolled(self.tech))

    def test_new_recovery_codes_replace_the_old(self):
        old = self.enrol(self.admin)
        new = self.client.post(reverse("two_factor"), {"action": "codes", "code": now_code(self.admin, 1)}).context["codes"]
        self.assertNotEqual(set(old), set(new))
        self.assertFalse(twofactor.use_recovery_code(self.admin, old[0]))
        self.assertTrue(twofactor.use_recovery_code(self.admin, new[0]))

    def test_admin_reset_and_server_command(self):
        self.enrol(self.tech)
        call_command("reset_2fa", "TECH1", stdout=StringIO())
        self.assertFalse(TwoFactor.objects.filter(user=self.tech).exists())
        self.assertFalse(RecoveryCode.objects.filter(user=self.tech).exists())

    def test_django_admin_reset_action(self):
        self.enrol(self.tech)
        self.enrol(self.admin)
        response = self.client.post("/admin/accounts/user/", {"action": "reset_two_factor", "_selected_action": [self.tech.pk]})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(twofactor.enrolled(self.tech))


@override_settings(TWO_FACTOR_REQUIRED="admins")
class CredentialChangeTests(TestCase):
    """A waiting sign-in and a verified session both end when the password or two-factor
    changes (security review 2026-12-22)."""

    def setUp(self):
        self.admin = User.objects.create_user("boss", password=PASSWORD, role=User.Role.ADMIN, is_staff=True,
                                              is_superuser=True)
        TwoFactorTests.enrol(self, self.admin, Client())

    def test_reset_while_waiting_at_the_code_step(self):
        attacker = Client()
        attacker.post(reverse("login"), {"username": "boss", "password": PASSWORD})  # old password
        self.admin.set_password("new-pass-456")
        self.admin.save()
        twofactor.turn_off(self.admin)
        self.assertRedirects(attacker.get(reverse("login_code")), reverse("login"), fetch_redirect_response=False)
        self.assertFalse(attacker.session.get("_auth_user_id"))
        self.assertEqual(attacker.get("/").status_code, 302)

    def test_factor_reset_alone_ends_a_waiting_sign_in(self):
        attacker = Client()
        attacker.post(reverse("login"), {"username": "boss", "password": PASSWORD})
        twofactor.turn_off(self.admin)
        TwoFactorTests.enrol(self, self.admin, Client())  # a new app
        attacker.post(reverse("login_code"), {"code": now_code(self.admin)})
        self.assertFalse(attacker.session.get("_auth_user_id"))

    def test_verified_session_ends_when_two_factor_is_set_up_again(self):
        browser = Client()
        browser.post(reverse("login"), {"username": "boss", "password": PASSWORD})
        browser.post(reverse("login_code"), {"code": now_code(self.admin, 1)})  # setup used this step
        self.assertEqual(browser.get(reverse("settings")).status_code, 200)
        twofactor.turn_off(self.admin)
        TwoFactorTests.enrol(self, self.admin, Client())
        self.assertRedirects(browser.get(reverse("settings")), reverse("login") + "?next=/settings/",
                             fetch_redirect_response=False)

    def test_own_password_change_keeps_this_browser(self):
        browser = Client()
        browser.post(reverse("login"), {"username": "boss", "password": PASSWORD})
        browser.post(reverse("login_code"), {"code": now_code(self.admin, 1)})  # setup used this step
        browser.post(reverse("password_change"), {"old_password": PASSWORD, "new_password1": "Another-pass-789",
                                                  "new_password2": "Another-pass-789"})
        self.assertEqual(browser.get(reverse("settings")).status_code, 200)

    def test_codes_on_the_settings_page_are_throttled(self):
        browser = Client()
        browser.force_login(self.admin)
        session = browser.session
        session["2fa_verified"] = twofactor.generation(self.admin)
        session.save()
        for _ in range(12):
            page = browser.post(reverse("two_factor"), {"action": "codes", "code": "000000"})
        self.assertContains(page, "Too many")
        page = browser.post(reverse("two_factor"), {"action": "codes", "code": now_code(self.admin)})
        self.assertNotIn("codes", page.context or {})  # still blocked, even with the right code


@override_settings(TWO_FACTOR_REQUIRED="off")
class SecondPassTests(TestCase):
    """Second review pass 2026-12-22."""

    def setUp(self):
        self.user = User.objects.create_user("opt", password=PASSWORD, role=User.Role.TECH)
        self.codes = TwoFactorTests.enrol(self, self.user, Client())

    def signed_in(self, code=None):
        browser = Client()
        browser.post(reverse("login"), {"username": "opt", "password": PASSWORD})
        browser.post(reverse("login_code"), {"code": code or now_code(self.user, 1)})  # each code works once
        self.assertEqual(browser.get(reverse("settings")).status_code, 200)
        return browser

    def test_removing_the_last_factor_ends_other_sessions(self):
        browser = self.signed_in()
        twofactor.turn_off(self.user)  # an admin's reset, from elsewhere
        self.assertEqual(browser.get(reverse("settings")).status_code, 302)

    def test_turning_it_off_yourself_keeps_this_browser(self):
        other = self.signed_in()
        browser = self.signed_in(self.codes[1])
        response = browser.post(reverse("two_factor"), {"action": "off", "code": self.codes[0]})
        self.assertRedirects(response, reverse("settings"), fetch_redirect_response=False)
        self.assertEqual(browser.get(reverse("settings")).status_code, 200)
        self.assertEqual(other.get(reverse("settings")).status_code, 302)

    def test_a_password_only_session_is_untouched(self):
        plain = User.objects.create_user("plain", password=PASSWORD, role=User.Role.TECH)
        browser = Client()
        browser.post(reverse("login"), {"username": "plain", "password": PASSWORD})
        self.assertEqual(browser.get(reverse("settings")).status_code, 200)
        self.assertEqual(browser.get(reverse("settings")).status_code, 200)
        self.assertTrue(plain.is_active)

    @override_settings(TWO_FACTOR_REQUIRED="techs", DUO_CLIENT_SECRET="s" * 40)
    def test_another_duo_setup_changes_the_fingerprint(self):
        with override_settings(DUO_API_HOST="api-aaaa1111.duosecurity.com", DUO_CLIENT_ID="DIAAAAAAAAAAAAAAAAAA"):
            self.assertTrue(twofactor.uses_duo(self.user))
            before = twofactor.generation(self.user)
        with override_settings(DUO_API_HOST="api-bbbb2222.duosecurity.com", DUO_CLIENT_ID="DIBBBBBBBBBBBBBBBBBB"):
            after = twofactor.generation(self.user)
        self.assertNotEqual(before, after)
