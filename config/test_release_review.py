"""Fixes from the release review before 1.0 (reviews/release-1.0-*, 2026-12-23)."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from accounts.test_two_factor import now_code
from config import version
from inventory.forms import DeviceForm, LicenseForm, pc_label
from inventory.models import Device, SoftwareLicense as License
from mail import graph
from reports import custom
from siteconfig import conf
from siteconfig.tests.test_first_run import GOOD, URL as SETUP_URL, make_code
from siteconfig.views import certificate
from tickets.models import Category, Ticket


class GraphCertificateTests(TestCase):
    """Compose always points MAIL_CERT/KEY at ./secrets/: a path with no file is no certificate."""

    def test_paths_without_files_mean_the_client_secret(self):
        folder = tempfile.mkdtemp()
        with override_settings(MAIL_CERT=f"{folder}/c.pem", MAIL_KEY=f"{folder}/k.pem",
                               MAIL_TENANT="t", MAIL_CLIENT="c", MAIL_MAILBOX="help@example.org",
                               MAIL_CLIENT_SECRET=""):
            self.assertFalse(graph.has_cert())
            self.assertIsNone(certificate())  # no red error on the Settings page
            self.assertFalse(graph.configured())  # neither a certificate nor a secret
            with override_settings(MAIL_CLIENT_SECRET="s3cret"):
                self.assertTrue(graph.configured())
                with mock.patch("mail.graph.msal.ConfidentialClientApplication") as app:
                    graph.Mailbox().app
                self.assertEqual(app.call_args.kwargs["client_credential"], "s3cret")

    def test_half_a_certificate_is_reported_not_skipped(self):
        folder = tempfile.mkdtemp()
        Path(folder, "c.pem").write_text("not really a certificate")
        with override_settings(MAIL_CERT=f"{folder}/c.pem", MAIL_KEY=f"{folder}/k.pem"):
            self.assertTrue(graph.has_cert())
            self.assertIn("error", certificate())


class HostnameTests(TestCase):
    def settings_with(self, **env):
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("HELPDESK_ALLOWED_HOSTS", "HELPDESK_CSRF_ORIGINS", "HELPDESK_HOSTNAME", "LEGACY_HOSTNAME")}
        code = "import json, config.settings as s; print(json.dumps([s.ALLOWED_HOSTS, s.CSRF_TRUSTED_ORIGINS]))"
        out = subprocess.run([sys.executable, "-c", code], env={**clean, "HELPDESK_DEBUG": "1", **env},
                             cwd=settings.BASE_DIR, capture_output=True, text=True, check=True).stdout
        return json.loads(out)

    def test_the_hostname_is_enough(self):
        self.assertEqual(self.settings_with(HELPDESK_HOSTNAME="help.example.org", LEGACY_HOSTNAME="sw.example.org"),
                         [["help.example.org", "sw.example.org"], ["https://help.example.org"]])

    def test_set_on_their_own_they_win(self):
        self.assertEqual(self.settings_with(HELPDESK_HOSTNAME="help.example.org", HELPDESK_ALLOWED_HOSTS="a, b",
                                            HELPDESK_CSRF_ORIGINS="https://a"),
                         [["a", "b"], ["https://a"]])

    def test_nothing_set_is_a_dev_box(self):
        self.assertEqual(self.settings_with(), [["localhost", "127.0.0.1"], []])


class UpstreamBranchTests(TestCase):
    def test_follows_the_checked_out_branch(self):
        d = Path(tempfile.mkdtemp())
        (d / "HEAD").write_text("ref: refs/heads/main\n")
        (d / "refs/remotes/origin").mkdir(parents=True)
        (d / "refs/remotes/origin/main").write_text("b" * 40 + "\n")
        self.assertEqual(version.git_head(d, version.upstream_ref(d)), "b" * 40)
        (d / "HEAD").write_text("ref: refs/heads/master\n")
        self.assertEqual(version.upstream_ref(d), "refs/remotes/origin/master")
        (d / "HEAD").write_text("c" * 40 + "\n")  # a release tag checked out: no branch to follow
        self.assertIsNone(version.upstream_ref(d))


class ReportFilterTests(TestCase):
    def setUp(self):
        self.gone = User.objects.create_user("gone", first_name="Gone", role=User.Role.TECH)
        self.other = User.objects.create_user("other", first_name="Other", role=User.Role.TECH)
        self.mine = Ticket.objects.create(summary="theirs", description="d", source="web", assignee=self.gone)
        Ticket.objects.create(summary="someone else's", description="d", source="web", assignee=self.other)

    def ids(self, filters):
        spec = {"source": "tickets", "columns": ["summary"], "filters": filters}
        columns, rows, _ = custom.run(spec)
        return sorted(r["summary"] for r in rows)

    def test_a_tech_who_left_still_filters(self):
        assignee = [{"field": "assignee", "op": "is", "value": str(self.gone.pk)}]
        self.assertEqual(self.ids(assignee), ["theirs"])
        self.gone.is_active = False
        self.gone.save()
        self.assertEqual(self.ids(assignee), ["theirs"])  # not everyone's tickets
        self.assertIn((str(self.gone.pk), "Gone (former)"), custom.techs())

    def test_a_choice_that_is_gone_matches_nothing(self):
        category = Category.objects.create(name="Old")
        Ticket.objects.filter(pk=self.mine.pk).update(category=category)
        spec = [{"field": "category", "op": "is", "value": str(category.pk)}]
        category_pk = category.pk
        Ticket.objects.update(category=None)
        category.delete()
        self.assertEqual(self.ids([{**spec[0], "value": str(category_pk)}]), [])

    def test_impossible_dates(self):
        self.assertIsNone(custom.parse_date("2026-02-30"))
        tech = User.objects.create_user("t", role=User.Role.TECH)
        self.client.force_login(tech)
        self.assertEqual(self.client.get("/reports/tickets-by-category/?start=2026-02-30&end=2026-03-01").status_code,
                         200)


@override_settings(MAIL_INTERNAL_DOMAIN="", MAIL_MAILBOX="", ORG_NAME="IT")
class SetupThenTwoFactorTests(TestCase):
    def setUp(self):
        for name in conf.SPECS:
            patcher = mock.patch.dict(os.environ, {conf.env_name(name): ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_setup_goes_to_two_factor_then_mail(self):
        with override_settings(TWO_FACTOR_REQUIRED="admins"):
            response = self.client.post(SETUP_URL, {"code": make_code(), **GOOD}, follow=True)
            self.assertEqual(response.redirect_chain[-1][0], reverse("two_factor"))
            self.assertContains(response, "First, two-factor sign-in")
            admin = User.objects.get(username="first")
            page = self.client.post(reverse("two_factor"), {"action": "confirm", "code": now_code(admin)})
            self.assertContains(page, f'href="{reverse("site_settings")}#mail"')

    def test_without_two_factor_straight_to_mail(self):
        response = self.client.post(SETUP_URL, {"code": make_code(), **GOOD})
        self.assertEqual(response["Location"], reverse("site_settings") + "#mail")


class DuoSaveTests(TestCase):
    def test_saving_duo_keeps_this_session(self):
        """Saving Duo settings changes every Duo user's sign-in fingerprint: other sessions end,
        the admin who saved stays signed in."""
        admin = User.objects.create_user("boss", role=User.Role.ADMIN, is_staff=True)
        state = {"generation": "before"}

        def save(post, user):
            state["generation"] = "after"
            return {}

        with mock.patch("accounts.twofactor.generation", side_effect=lambda user: state["generation"]), \
                mock.patch("siteconfig.views.apply", side_effect=save):
            self.client.force_login(admin)
            session = self.client.session
            session["2fa_verified"] = "before"
            session.save()
            response = self.client.post(reverse("site_settings"), {"action": "save"}, follow=True)
        self.assertEqual(response.redirect_chain[-1][0], reverse("site_settings"))
        self.assertContains(response, "Settings saved.")


class InventoryFormTests(TestCase):
    def test_license_on_a_pc_with_a_shared_name_saves(self):
        a = Device.objects.create(hostname="PC-1")
        b = Device.objects.create(hostname="PC-1", asset_tag="T-2")
        lic = License.objects.create(name="Office")
        lic.devices.set([a, b])
        form = LicenseForm(instance=lic)
        self.assertEqual(sorted(form.initial["on_pcs"].splitlines()), sorted([f"#{a.pk}", "T-2"]))
        self.assertEqual(pc_label(Device.objects.create(hostname="PC-9")), "PC-9")
        data = {"name": "Office", "titles": "", "on_pcs": form.initial["on_pcs"], "seat_limit": "", "notes": "x"}
        bound = LicenseForm(data, instance=lic)
        bound.is_valid()
        self.assertNotIn("on_pcs", bound.errors)
        self.assertEqual(set(bound.cleaned_data["on_pcs"]), {a, b})

    def test_retiring_a_duplicate_serial(self):
        Device.objects.create(hostname="PC-A", serial_number="ABC123")
        twin = Device.objects.create(hostname="PC-B", serial_number="ABC123")
        form = DeviceForm({"hostname": "PC-B", "serial_number": "ABC123"}, instance=twin)
        form.is_valid()
        self.assertIn("serial_number", form.errors)
        form = DeviceForm({"hostname": "PC-B", "serial_number": "ABC123", "retired": "on"}, instance=twin)
        form.is_valid()
        self.assertNotIn("serial_number", form.errors)
