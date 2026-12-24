import os
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from siteconfig import conf, setup
from siteconfig.models import Option, SetupCode

URL = reverse("first_run")
GOOD = {"username": "first", "display_name": "First Admin", "email": "first@example.org",
        "password1": "a long Passphrase 4 setup", "password2": "a long Passphrase 4 setup",
        "org_name": "Example Co", "domain": "Example.ORG"}


def make_code():
    out = StringIO()
    call_command("setup_code", stdout=out)
    text = out.getvalue()
    return next(line.strip() for line in text.splitlines() if line.strip().count("-") == setup.GROUPS - 1)


@override_settings(MAIL_INTERNAL_DOMAIN="", MAIL_MAILBOX="", ORG_NAME="IT")
class FirstRunTests(TestCase):
    def setUp(self):
        for name in conf.SPECS:  # a developer's shell may have some set
            patcher = mock.patch.dict(os.environ, {conf.env_name(name): ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_code_is_printed_once_and_only_its_hash_kept(self):
        code = make_code()
        self.assertEqual(len(code.replace("-", "")), setup.GROUPS * setup.GROUP_LEN)
        row = SetupCode.objects.get()
        self.assertNotIn(code.replace("-", ""), row.code_hash.upper())
        self.assertEqual(setup.check(code.lower()), "")  # typed in lower case, or without dashes: fine
        self.assertEqual(setup.check(code.replace("-", "")), "")
        make_code()
        self.assertEqual(SetupCode.objects.count(), 1)
        self.assertNotEqual(setup.check(code), "")  # a new code replaces the old one

    def test_no_code_and_closed_once_an_admin_exists(self):
        User.objects.create_user("boss", role=User.Role.ADMIN)
        out = StringIO()
        call_command("setup_code", stdout=out)
        self.assertEqual(out.getvalue(), "")
        self.assertFalse(SetupCode.objects.exists())
        self.assertRedirects(self.client.get(URL), reverse("queue"), fetch_redirect_response=False)
        self.assertEqual(self.client.post(URL, {"code": "x", **GOOD}).status_code, 302)
        self.assertFalse(User.objects.filter(username="first").exists())

    def test_visitors_are_sent_to_setup_only_while_open(self):
        self.assertEqual(self.client.get(reverse("login")).status_code, 200)  # no code: nothing changes
        make_code()
        self.assertRedirects(self.client.get(reverse("login")), URL)
        self.assertRedirects(self.client.get("/"), URL, fetch_redirect_response=False)
        self.assertNotEqual(self.client.post("/api/agent/v1/enroll").get("Location"), URL)  # agents untouched

    def test_setup_makes_the_admin_and_saves_together(self):
        code = make_code()
        response = self.client.post(URL, {"code": code, **GOOD})
        self.assertRedirects(response, reverse("site_settings") + "#mail", fetch_redirect_response=False)
        user = User.objects.get(username="first")
        self.assertTrue(user.is_admin and user.is_staff and user.is_superuser)
        self.assertTrue(user.check_password(GOOD["password1"]))
        self.assertEqual(conf.ORG_NAME, "Example Co")
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "example.org")
        with self.assertRaises(conf.Locked):  # set once
            conf.save("MAIL_INTERNAL_DOMAIN", "evil.example")
        self.assertFalse(SetupCode.objects.exists())
        self.assertEqual(self.client.get(reverse("site_settings")).status_code, 200)  # signed in as the admin
        self.assertEqual(conf.MAIL_MODE, "off")  # mail stays off
        self.client.logout()
        self.assertEqual(self.client.get(reverse("login")).status_code, 200)  # closed for good

    def test_wrong_codes_are_counted_and_lock_it(self):
        code = make_code()
        for _ in range(setup.MAX_TRIES):
            self.assertContains(self.client.post(URL, {"code": "WRONG", **GOOD}), "isn&#x27;t the code")
        self.assertContains(self.client.post(URL, {"code": code, **GOOD}), "Too many wrong codes")
        self.assertFalse(User.objects.exists())
        code = make_code()  # a restart makes a new code and starts the count again
        self.client.post(URL, {"code": code, **GOOD})
        self.assertTrue(User.objects.filter(username="first").exists())

    def test_code_expires(self):
        code = make_code()
        SetupCode.objects.update(created_at=timezone.now() - setup.LIFETIME - timedelta(minutes=1))
        self.assertContains(self.client.post(URL, {"code": code, **GOOD}), "expired")
        self.assertFalse(User.objects.exists())

    def test_bad_fields_save_nothing_and_keep_the_rest(self):
        code = make_code()
        response = self.client.post(URL, {"code": code, **GOOD, "password1": "password", "password2": "password",
                                          "domain": "you@example.org"})
        self.assertContains(response, "too common")
        self.assertContains(response, "Just the domain")
        self.assertContains(response, 'value="Example Co"')
        self.assertNotContains(response, "a long Passphrase")
        self.assertFalse(User.objects.exists())
        self.assertFalse(Option.objects.exists())
        self.assertEqual(SetupCode.objects.get().tries, 0)  # the code was right

    def test_domain_from_env_is_left_alone(self):
        code = make_code()
        with mock.patch.dict(os.environ, {"HELPDESK_MAIL_INTERNAL_DOMAIN": "corp.example"}), \
                override_settings(MAIL_INTERNAL_DOMAIN="corp.example"):
            self.assertContains(self.client.get(URL), 'value="corp.example" disabled')
            self.client.post(URL, {"code": code, **GOOD})
        self.assertTrue(User.objects.filter(username="first").exists())
        self.assertFalse(Option.objects.filter(name="MAIL_INTERNAL_DOMAIN").exists())

    def test_secrets_hidden_from_error_reports(self):
        response = self.client.post(URL, {"code": "x", **GOOD})
        self.assertIn("password1", response.wsgi_request.sensitive_post_parameters)
        self.assertIn("code", response.wsgi_request.sensitive_post_parameters)


@override_settings(MAIL_INTERNAL_DOMAIN="", MAIL_MAILBOX="", ORG_NAME="IT")
class FirstRunReviewTests(TestCase):
    """From the agy + codex review of d73a22b."""

    def setUp(self):
        for name in conf.SPECS:
            patcher = mock.patch.dict(os.environ, {conf.env_name(name): ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_code_checked_again_under_the_lock(self):
        old = make_code()
        make_code()  # replaced (a restart) after the old one passed the first check
        with mock.patch("siteconfig.setup.check", return_value=""):
            response = self.client.post(URL, {"code": old, **GOOD})
        self.assertContains(response, "isn&#x27;t the code")
        self.assertFalse(User.objects.exists())

    def test_code_is_not_sent_back(self):
        code = make_code()
        response = self.client.post(URL, {"code": code, **GOOD, "password2": "different"})
        self.assertContains(response, "don&#x27;t match")
        self.assertNotContains(response, code)
        self.assertContains(response, "Paste the code again")

    def test_reopened_setup_keeps_a_saved_domain(self):
        conf.save("MAIL_INTERNAL_DOMAIN", "corp.example")  # from before every admin was removed
        code = make_code()
        self.assertContains(self.client.get(URL), 'value="corp.example" disabled')
        self.client.post(URL, {"code": code, **GOOD})
        self.assertTrue(User.objects.filter(username="first").exists())
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "corp.example")

    def test_too_long_is_a_form_error(self):
        code = make_code()
        response = self.client.post(URL, {"code": code, **GOOD, "username": "u" * 151, "display_name": "d" * 300})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "too long", count=2)
        self.assertFalse(User.objects.exists())
