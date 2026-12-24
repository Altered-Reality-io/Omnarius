import os
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings

from accounts.models import User
from siteconfig import conf
from siteconfig.models import Option


class LookupTests(TestCase):
    def test_default_comes_from_settings(self):
        with override_settings(MAIL_DONE_FOLDER="Done"):
            self.assertEqual(conf.MAIL_DONE_FOLDER, "Done")
            self.assertEqual(conf.resolve("MAIL_DONE_FOLDER")[1], conf.DEFAULT)

    def test_saved_value_wins_over_the_default(self):
        conf.save("MAIL_DONE_FOLDER", "  Closed ")
        self.assertEqual(conf.MAIL_DONE_FOLDER, "Closed")
        self.assertEqual(conf.resolve("MAIL_DONE_FOLDER")[1], conf.SAVED)
        conf.clear("MAIL_DONE_FOLDER")
        self.assertEqual(conf.resolve("MAIL_DONE_FOLDER")[1], conf.DEFAULT)

    def test_server_environment_wins_and_locks(self):
        Option.objects.create(name="MAIL_MODE", value="live")  # e.g. saved before .env was set
        with mock.patch.dict(os.environ, {"HELPDESK_MAIL_MODE": "off"}), override_settings(MAIL_MODE="off"):
            self.assertEqual(conf.MAIL_MODE, "off")
            self.assertEqual(conf.resolve("MAIL_MODE")[1], conf.ENV)
            with self.assertRaises(conf.Locked):
                conf.save("MAIL_MODE", "shadow")
        with mock.patch.dict(os.environ, {"HELPDESK_MAIL_MODE": "  "}):
            self.assertEqual(conf.MAIL_MODE, "live")  # blank in .env doesn't count

    def test_types_are_checked(self):
        conf.save("MAIL_POLL_SECONDS", "90")
        self.assertEqual(conf.MAIL_POLL_SECONDS, 90)
        conf.save("MAIL_SAVE_SENT", "false")
        self.assertIs(conf.MAIL_SAVE_SENT, False)
        conf.save("MAIL_LIVE_SENDERS", "A@x.com, b@x.com ,")
        self.assertEqual(conf.MAIL_LIVE_SENDERS, ["a@x.com", "b@x.com"])
        with self.assertRaises(ValueError):
            conf.save("MAIL_POLL_SECONDS", "soon")
        with self.assertRaises(ValueError):
            conf.save("MAIL_MODE", "loud")
        with self.assertRaises(AttributeError):
            conf.NOT_A_SETTING

    def test_secrets_are_encrypted(self):
        conf.save("MAIL_PASSWORD", "hunter2")
        stored = Option.objects.get(name="MAIL_PASSWORD").value
        self.assertNotIn("hunter2", str(stored))
        self.assertEqual(conf.MAIL_PASSWORD, "hunter2")
        # Copied onto another setting's row, it doesn't decrypt (the name is bound in).
        Option.objects.create(name="MAIL_SMTP_PASSWORD", value=stored)
        self.assertEqual(conf.MAIL_SMTP_PASSWORD, "")
        # A new SECRET_KEY can't read it: it reads as blank, to be entered again.
        with override_settings(SECRET_KEY="another-key"):
            self.assertEqual(conf.MAIL_PASSWORD, "")

    def test_unset_settings_follow_what_was_saved(self):
        with override_settings(MAIL_USER="", MAIL_SMTP_HOST="", MAIL_INTERNAL_DOMAIN="", MAIL_SMTP_PASSWORD=""):
            conf.save("MAIL_MAILBOX", "help@example.org")
            conf.save("MAIL_IMAP_HOST", "mail.example.org")
            conf.save("MAIL_PASSWORD", "pw")
            conf.save("MAIL_SMTP_PORT", 465)
            self.assertEqual(conf.MAIL_USER, "help@example.org")
            self.assertEqual(conf.MAIL_SMTP_USER, "help@example.org")
            self.assertEqual(conf.MAIL_SMTP_HOST, "mail.example.org")
            self.assertEqual(conf.MAIL_SMTP_PASSWORD, "pw")
            self.assertEqual(conf.MAIL_SMTP_TLS, "ssl")
            # Not the internal domain: that one is only ever chosen on purpose.
            self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "")
            conf.save("MAIL_USER", "login1")
            self.assertEqual(conf.MAIL_SMTP_USER, "login1")

    def test_internal_domain_is_set_once(self):
        user = User.objects.create_user("boss", role=User.Role.ADMIN)
        conf.save("MAIL_INTERNAL_DOMAIN", "example.org", user, allow_once=True)
        with self.assertRaises(conf.Locked):
            conf.save("MAIL_INTERNAL_DOMAIN", "evil.example", user)
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "example.org")

    def test_internal_domain_set_once_even_racing(self):
        conf.save("MAIL_INTERNAL_DOMAIN", "example.org")  # the page's first save: allowed once
        with self.assertRaises(conf.Locked):
            conf.save("MAIL_INTERNAL_DOMAIN", "example.net")
        self.assertEqual(Option.objects.filter(name="MAIL_INTERNAL_DOMAIN").count(), 1)

    def test_internal_domain_is_normalised_everywhere(self):
        conf.save("MAIL_INTERNAL_DOMAIN", " @Example.ORG ", allow_once=True)
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "example.org")
        for bad in ("you@example.org", "localhost", "exa mple.org", ""):
            with self.assertRaises(ValueError):
                conf.save("MAIL_INTERNAL_DOMAIN", bad, allow_once=True)

    @override_settings(MAIL_MAILBOX="help@example.org", MAIL_INTERNAL_DOMAIN="example.org")
    def test_domain_worked_out_from_env_mailbox_is_locked(self):
        # A server whose .env has the mailbox but not the domain (settings.py works it out).
        with mock.patch.dict(os.environ, {"HELPDESK_MAIL_MAILBOX": "help@example.org",
                                          "HELPDESK_MAIL_INTERNAL_DOMAIN": ""}):
            self.assertEqual(conf.resolve("MAIL_INTERNAL_DOMAIN"), ("example.org", conf.ENV))
            with self.assertRaises(conf.Locked):
                conf.save("MAIL_INTERNAL_DOMAIN", "evil.example")
            conf.save("MAIL_INTERNAL_DOMAIN", "example.net", allow_once=True)  # manage.py still can
            self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "example.net")

    def test_numbers_are_checked_on_save(self):
        for name, bad in (("MAIL_IMAP_PORT", 0), ("MAIL_IMAP_PORT", 70000), ("MAIL_POLL_SECONDS", 0),
                          ("WARRANTY_REMIND_DAYS", -1), ("MAIL_POLL_SECONDS", "x")):
            with self.assertRaises(ValueError):
                conf.save(name, bad)
        with self.assertRaises(ValueError):
            conf.save("MAIL_MODE", "loud")
        conf.save("MAIL_IMAP_PORT", "993")
        self.assertEqual(conf.MAIL_IMAP_PORT, 993)

    def test_a_broken_settings_table_is_not_read_as_defaults(self):
        from django.db import DatabaseError
        conf.save("AGENT_AUTO_APPROVE_KNOWN_SERIAL", False)
        conf.MAIL_MODE  # the table is known to exist now
        with mock.patch.object(Option.objects, "all", side_effect=DatabaseError("permission denied")):
            with self.assertRaises(DatabaseError):
                conf.AGENT_AUTO_APPROVE_KNOWN_SERIAL

    def test_refresh_after_a_rolled_back_save(self):
        from django.db import transaction
        conf.save("MAIL_DONE_FOLDER", "A")
        with conf.cached():
            try:
                with transaction.atomic():
                    conf.save("MAIL_DONE_FOLDER", "B")
                    raise RuntimeError
            except RuntimeError:
                conf.refresh()
            self.assertEqual(conf.MAIL_DONE_FOLDER, "A")

    def test_unreadable_secret_is_said(self):
        conf.save("MAIL_PASSWORD", "pw")
        self.assertFalse(conf.unreadable("MAIL_PASSWORD"))
        conf._unreadable_said.clear()  # said once per process
        with override_settings(SECRET_KEY="another-key"), self.assertLogs("siteconfig.conf", "WARNING"):
            self.assertTrue(conf.unreadable("MAIL_PASSWORD"))

    def test_cached_reads_once(self):
        conf.save("MAIL_DONE_FOLDER", "A")
        with conf.cached():
            with self.assertNumQueries(0):
                for _ in range(5):
                    conf.MAIL_DONE_FOLDER
            conf.save("MAIL_DONE_FOLDER", "B")  # saving inside updates the cached copy
            self.assertEqual(conf.MAIL_DONE_FOLDER, "B")


class WorkerTests(TestCase):
    def test_mail_switched_on_from_the_page_needs_no_restart(self):
        out, err = StringIO(), StringIO()
        conf.save("MAIL_MODE", "live")  # but no mailbox set up
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HELPDESK_MAIL_MODE", None)
            call_command("worker", "--once", stdout=out, stderr=err)  # reported, not a crash
        self.assertIn("not polling mail", out.getvalue())

    def test_mail_on_in_env_but_broken_still_fails_loudly(self):
        from django.core.management import CommandError
        with mock.patch.dict(os.environ, {"HELPDESK_MAIL_MODE": "live"}), override_settings(MAIL_MODE="live"):
            with self.assertRaises(CommandError):
                call_command("worker", "--once", stdout=StringIO(), stderr=StringIO())


@override_settings(MAIL_TENANT="t", MAIL_CLIENT="c", MAIL_MAILBOX="help@example.org", MAIL_CERT="", MAIL_KEY="",
                   MAIL_CLIENT_SECRET="", MAIL_BACKEND="graph")
class GraphSignInTests(TestCase):
    def test_client_secret_saved_on_the_page_is_enough(self):
        from mail import backend, graph
        self.assertFalse(graph.configured())
        self.assertIn("client secret or certificate", backend.missing())
        conf.save("MAIL_CLIENT_SECRET", "s3cret")
        self.assertTrue(graph.configured())
        with mock.patch("mail.graph.msal.ConfidentialClientApplication") as app:
            graph.Mailbox().app
        self.assertEqual(app.call_args.kwargs["client_credential"], "s3cret")

    def test_certificate_still_wins(self):
        import tempfile

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        from datetime import datetime, timedelta, timezone

        from mail import graph
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(1).not_valid_before(now).not_valid_after(now + timedelta(days=1))
                .sign(key, hashes.SHA256()))
        folder = tempfile.mkdtemp()
        with open(f"{folder}/c.pem", "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        with open(f"{folder}/k.pem", "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
        conf.save("MAIL_CLIENT_SECRET", "s3cret")
        with override_settings(MAIL_CERT=f"{folder}/c.pem", MAIL_KEY=f"{folder}/k.pem"), \
                mock.patch("mail.graph.msal.ConfidentialClientApplication") as app:
            graph.Mailbox().app
        self.assertIn("private_key", app.call_args.kwargs["client_credential"])


    def test_mailbox_works_again_after_close(self):
        # The worker keeps one Mailbox and poll_once closes it after every pass.
        import httpx

        from mail import graph
        conf.save("MAIL_CLIENT_SECRET", "s3cret")
        seen = []
        transport = httpx.MockTransport(lambda request: seen.append(request.url.path) or httpx.Response(200, json={}))
        real = httpx.Client
        with mock.patch("mail.graph.msal.ConfidentialClientApplication") as app, \
                mock.patch("mail.graph.httpx.Client", lambda **kw: real(transport=transport, **kw)):
            app.return_value.acquire_token_for_client.return_value = {"access_token": "x"}
            mailbox = graph.Mailbox()
            mailbox.request("GET", "mailFolders")
            mailbox.close()
            mailbox.request("GET", "mailFolders")
            mailbox.close()
        self.assertEqual(len(seen), 2)


class SettingCommandTests(TestCase):
    def run_cmd(self, *args):
        out = StringIO()
        call_command("setting", *args, stdout=out)
        return out.getvalue()

    def test_list_set_show_clear(self):
        self.assertIn("mail_done_folder", self.run_cmd())
        self.assertIn("= Closed (saved)", self.run_cmd("mail_done_folder", "Closed"))
        self.assertEqual(conf.MAIL_DONE_FOLDER, "Closed")
        self.assertIn("(default)", self.run_cmd("MAIL_DONE_FOLDER", "--clear"))

    def test_internal_domain_can_be_changed_from_the_server(self):
        conf.save("MAIL_INTERNAL_DOMAIN", "example.org", allow_once=True)
        self.run_cmd("mail_internal_domain", "example.net")
        self.assertEqual(conf.MAIL_INTERNAL_DOMAIN, "example.net")

    def test_secrets_never_printed(self):
        with mock.patch("siteconfig.management.commands.setting.getpass.getpass", return_value="hunter2"):
            out = self.run_cmd("mail_password", "-")
        self.assertNotIn("hunter2", out + self.run_cmd() + self.run_cmd("mail_password"))
        self.assertIn("(set)", out)
        self.assertEqual(conf.MAIL_PASSWORD, "hunter2")

    def test_refusals(self):
        from django.core.management import CommandError
        with self.assertRaises(CommandError):
            self.run_cmd("nope", "x")
        with self.assertRaises(CommandError):
            self.run_cmd("mail_mode", "loud")
        with mock.patch.dict(os.environ, {"HELPDESK_MAIL_MODE": "off"}):
            with self.assertRaises(CommandError):
                self.run_cmd("mail_mode", "live")
