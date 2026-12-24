import os
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from siteconfig import conf
from siteconfig.layout import SECTIONS
from siteconfig.models import Option

URL = reverse("site_settings")


@override_settings(MAIL_DONE_FOLDER="Completed", MAIL_POLL_SECONDS=60, MAIL_SAVE_SENT=True, MAIL_MAILBOX="",
                   MAIL_INTERNAL_DOMAIN="", MAIL_PASSWORD="", MAIL_MODE="off", AGENT_ENROLLMENT_KEY="")
class SettingsPageTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("boss", role=User.Role.ADMIN)
        self.client.force_login(self.admin)
        for name in conf.SPECS:  # a developer's shell may have some set
            patcher = mock.patch.dict(os.environ, {conf.env_name(name): ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, **data):
        return self.client.post(URL, {"action": "save", **data})

    def test_every_setting_is_on_the_page_once(self):
        shown = [name for _, _, _, items in SECTIONS for name, _, _ in items]
        self.assertEqual(sorted(shown), sorted(conf.SPECS))

    def test_admins_only(self):
        self.client.force_login(User.objects.create_user("tech", role=User.Role.TECH))
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.assertEqual(self.post(MAIL_DONE_FOLDER="X").status_code, 403)
        self.assertFalse(Option.objects.exists())

    def test_save_only_what_changed(self):
        self.assertEqual(self.client.get(URL).status_code, 200)
        response = self.post(MAIL_DONE_FOLDER="Handled", MAIL_POLL_SECONDS="60", ORG_NAME="IT")
        self.assertRedirects(response, URL)
        self.assertEqual(list(Option.objects.values_list("name", flat=True)), ["MAIL_DONE_FOLDER"])
        self.assertEqual(conf.MAIL_DONE_FOLDER, "Handled")
        self.assertEqual(Option.objects.get().updated_by, self.admin)
        self.assertContains(self.client.get(URL), "by boss")

    def test_a_bad_value_saves_nothing(self):
        response = self.post(MAIL_DONE_FOLDER="Handled", MAIL_POLL_SECONDS="soon")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "A whole number")
        self.assertFalse(Option.objects.exists())

    def test_checkboxes(self):
        self.post(MAIL_SAVE_SENT__present="1")  # unticked
        self.assertIs(conf.MAIL_SAVE_SENT, False)
        self.post(MAIL_SAVE_SENT__present="1", MAIL_SAVE_SENT="1")
        self.assertIs(conf.MAIL_SAVE_SENT, True)

    def test_secrets_kept_replaced_removed_and_never_shown(self):
        self.post(MAIL_PASSWORD="hunter2")
        self.assertEqual(conf.MAIL_PASSWORD, "hunter2")
        self.post(MAIL_PASSWORD="")  # blank keeps it
        self.assertEqual(conf.MAIL_PASSWORD, "hunter2")
        self.assertNotContains(self.client.get(URL), "hunter2")
        self.post(MAIL_PASSWORD="", MAIL_PASSWORD__clear="1")
        self.assertEqual(conf.MAIL_PASSWORD, "")

    def test_server_settings_are_locked(self):
        with mock.patch.dict(os.environ, {"HELPDESK_MAIL_MODE": "shadow"}), override_settings(MAIL_MODE="shadow"):
            html = self.client.get(URL).content.decode()
            self.assertIn("set by the server", html)
            self.assertNotIn('name="MAIL_MODE"', html)
            self.post(MAIL_MODE="live")
            self.assertEqual(conf.MAIL_MODE, "shadow")
        self.assertFalse(Option.objects.filter(name="MAIL_MODE").exists())

    def test_internal_domain_set_once(self):
        self.post(MAIL_INTERNAL_DOMAIN="you@example.org")
        self.assertFalse(Option.objects.exists())
        self.post(MAIL_INTERNAL_DOMAIN="example.org")
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "example.org")
        html = self.client.get(URL).content.decode()
        self.assertNotIn('name="MAIL_INTERNAL_DOMAIN"', html)
        self.assertIn("manage.py setting mail_internal_domain", html)
        self.post(MAIL_INTERNAL_DOMAIN="evil.example")  # a forged form
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "example.org")

    def test_new_enrollment_key_shown_once(self):
        response = self.client.post(URL, {"action": "new_enrollment_key"})
        self.assertRedirects(response, URL, fetch_redirect_response=False)  # so a refresh doesn't make another one
        key = conf.AGENT_ENROLLMENT_KEY
        self.assertGreater(len(key), 30)
        self.assertContains(self.client.get(URL), key)
        self.assertNotContains(self.client.get(URL), key)
        self.assertNotIn(key, str(Option.objects.get(name="AGENT_ENROLLMENT_KEY").value))

    def test_save_and_test_mail(self):
        with mock.patch("siteconfig.views.test_mail", return_value=[(False, "IMAP: login refused")]):
            response = self.client.post(URL, {"action": "test", "MAIL_DONE_FOLDER": "Handled"}, follow=True)
        self.assertEqual(conf.MAIL_DONE_FOLDER, "Handled")
        self.assertContains(response, "login refused")

    def test_mail_test_says_whats_missing(self):
        from siteconfig.views import test_mail
        with override_settings(MAIL_TENANT="", MAIL_IMAP_HOST="", MAIL_BACKEND=""):
            ok, what = test_mail()[0]
        self.assertFalse(ok)
        self.assertIn("missing", what)


@override_settings(MAIL_MAILBOX="", MAIL_INTERNAL_DOMAIN="", MAIL_MODE="off", AGENT_ENROLLMENT_KEY="",
                   MAIL_DONE_FOLDER="Completed", MAIL_POLL_SECONDS=60)
class ReviewFixTests(TestCase):
    """From the 2026-12-22 agy + codex review."""

    def setUp(self):
        self.client.force_login(User.objects.create_user("boss", role=User.Role.ADMIN))
        for name in conf.SPECS:
            patcher = mock.patch.dict(os.environ, {conf.env_name(name): ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, **data):
        return self.client.post(URL, {"action": "save", **data})

    def test_domain_doesnt_follow_the_mailbox_and_is_suggested(self):
        self.post(MAIL_MAILBOX="help@first.example")
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "")
        html = self.client.get(URL).content.decode()
        self.assertIn('placeholder="first.example"', html)
        self.post(MAIL_INTERNAL_DOMAIN="First.Example")
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "first.example")
        self.post(MAIL_MAILBOX="help@second.example")
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "first.example")

    def test_bad_value_keeps_the_rest_of_what_was_typed(self):
        response = self.post(MAIL_DONE_FOLDER="Handled", MAIL_IMAP_PORT="70000")
        self.assertContains(response, "from 1 to 65535")
        self.assertContains(response, 'value="Handled"')
        self.assertEqual(conf.MAIL_DONE_FOLDER, "Completed")

    def test_enter_saves_and_the_key_button_has_its_own_form(self):
        html = self.client.get(URL).content.decode()
        form = html[html.index('class="card form-card settings site-settings"'):]
        first_button = form[form.index("<button"):]
        self.assertIn('value="new_enrollment_key"', first_button[:300])  # it's first in the page...
        self.assertIn('form="new-key-form"', first_button[:200])  # ...but belongs to another form
        own = [b for b in form.split("<button")[1:] if 'form="new-key-form"' not in b[:200]]
        self.assertIn('value="save"', own[0][:200])

    def test_secrets_are_hidden_from_error_reports(self):
        response = self.post(MAIL_PASSWORD="hunter2")
        self.assertIn("MAIL_PASSWORD", response.wsgi_request.sensitive_post_parameters)
        page = self.client.get(URL)
        field = next(f for s in page.context["sections"] for f in s["fields"] if f["name"] == "MAIL_PASSWORD")
        self.assertEqual(field["value"], "")  # not in the template context at all
        self.assertTrue(field["is_set"])

    def test_unreadable_secret_says_so(self):
        conf.save("MAIL_PASSWORD", "pw")
        conf._unreadable_said.clear()
        with mock.patch.object(conf, "_key", return_value=b"k" * 32), self.assertLogs("siteconfig.conf", "WARNING"):
            self.assertContains(self.client.get(URL), "saved, but can't be read")

    def test_dev_tag(self):
        self.assertNotContains(self.client.get(URL), "dev-tag")
        with override_settings(DEBUG=True):
            self.assertContains(self.client.get(URL), "dev-tag")
