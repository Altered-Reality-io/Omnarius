import os
import re
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from accounts.models import User
from inventory.models import Device
from siteconfig import conf
from siteconfig.models import SetupCode
from tickets.models import Ticket


@override_settings(MAIL_INTERNAL_DOMAIN="", ORG_NAME="IT", AGENT_ENROLLMENT_KEY="")
class LoadDemoTests(TestCase):
    def setUp(self):
        for name in conf.SPECS:  # a developer's shell may have some set
            patcher = mock.patch.dict(os.environ, {conf.env_name(name): ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    def load(self):
        out = StringIO()
        call_command("load_demo", stdout=out)
        return out.getvalue()

    def test_fresh_install_gets_a_clinic_and_an_admin(self):
        call_command("setup_code", stdout=StringIO())
        out = self.load()
        self.assertIn("Sign in as admin / ", out)
        admin = User.objects.get(username="admin")
        self.assertTrue(admin.is_admin)
        self.assertFalse(SetupCode.objects.exists())  # the setup page is closed
        self.assertGreater(Ticket.objects.count(), 50)
        self.assertGreater(Device.objects.count(), 40)
        self.assertEqual(conf.ORG_NAME, "Juniper Ridge Clinic")
        self.assertTrue(conf.AGENT_ENROLLMENT_KEY)
        # Everything invented: no address outside example.com.
        self.assertFalse(User.objects.exclude(email="").exclude(email__endswith="@example.com").exists())
        self.assertFalse(Device.objects.exclude(serial_number__startswith="DEMO").exists())

    def test_the_vault_has_keys_that_open(self):
        from inventory import vault
        from inventory.models import RecoveryKey

        out = self.load()
        passphrase = re.search(r"vault passphrase: (\S+)", out).group(1)
        key = RecoveryKey.objects.first()
        self.assertGreater(RecoveryKey.objects.count(), 10)
        text = vault.reveal(key, passphrase, user=User.objects.get(username="admin"), reason="demo")
        self.assertRegex(text, r"^(\d{6}-){7}\d{6}$")

    def test_an_existing_vault_is_kept(self):
        from inventory import vault
        from inventory.models import RecoveryKey

        boss = User.objects.create_user("boss", role=User.Role.ADMIN, is_staff=True)
        mine, _ = vault.create("my own passphrase", boss)
        out = self.load()
        self.assertNotIn("vault passphrase", out)
        self.assertEqual(set(RecoveryKey.objects.values_list("vault_key_id", flat=True)), {mine.key_id})

    def test_the_first_admin_joins_in(self):
        boss = User.objects.create_user("boss", role=User.Role.ADMIN, is_staff=True)
        out = self.load()
        self.assertIn("Sign in as boss", out)
        self.assertFalse(User.objects.filter(username="admin").exists())
        self.assertTrue(Ticket.objects.filter(assignee=boss).exists())

    def test_never_on_an_install_with_data(self):
        Ticket.objects.create(summary="real", description="", source="web")
        with self.assertRaises(CommandError):
            self.load()
        self.assertEqual(Ticket.objects.count(), 1)
        Ticket.objects.all().delete()
        Device.objects.create(hostname="REAL-PC")
        with self.assertRaises(CommandError):
            self.load()
        self.assertFalse(User.objects.filter(username="sam.ortiz").exists())
