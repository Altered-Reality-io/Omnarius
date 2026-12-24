import base64
import json

from cryptography.hazmat.primitives.asymmetric import rsa
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from agents.models import Agent
from agents.services import issue_token
from inventory import vault
from inventory.models import Device, RecoveryKey, RecoveryKeyAccess, VaultEvent

PASSPHRASE = "correct horse battery staple"
RECOVERY = "123456-234567-345678-456789-567890-678901-789012-890123"
PROTECTOR = "{1A2B3C4D-1111-2222-3333-444455556666}"


def agent_side_encrypt(key, text):
    """What VaultKey.Encrypt does in C#: build the key from n/e, OAEP-SHA256."""
    n = int.from_bytes(base64.b64decode(key["n"]), "big")
    e = int.from_bytes(base64.b64decode(key["e"]), "big")
    public = rsa.RSAPublicNumbers(e, n).public_key()
    return base64.b64encode(public.encrypt(text.encode(), vault.OAEP)).decode()


@override_settings(AGENT_ENROLLMENT_KEY="k")
class VaultTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.jordan = User.objects.create_user("jordan", email="jordan@example.com", role=User.Role.ADMIN)
        cls.vault, cls.code = vault.create(PASSPHRASE, cls.jordan)
        cls.device = Device.objects.create(hostname="L-ABC1234", serial_number="ABC1234")
        cls.agent = Agent.objects.create(kind=Agent.Kind.NATIVE, uid="u1", device=cls.device,
                                         status=Agent.Status.APPROVED)

    def setUp(self):
        self.client.force_login(self.jordan)
        self.token = issue_token(self.agent)
        self.agent.save()

    def post(self, path, body):
        return self.client.post(f"/api/agent/v1/{path}", json.dumps(body), content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {self.token}")

    def report_key(self, protector=PROTECTOR):
        key = self.post("checkin", {}).json()["vault"]
        self.assertEqual(key["key_id"], self.vault.key_id)
        ciphertext = agent_side_encrypt(key, RECOVERY)
        return self.post("report", {"bitlocker_keys": [
            {"drive": "C:", "protector_id": protector, "ciphertext": ciphertext, "key_id": key["key_id"]}]})

    def test_wrong_passphrase_and_short_passphrase(self):
        with self.assertRaises(vault.WrongPassphrase):
            vault.unlock(self.vault, "nope")
        with self.assertRaises(ValueError):
            vault.change_passphrase(self.vault, PASSPHRASE, "short")

    def test_agent_key_is_stored_encrypted_and_revealed_with_audit(self):
        self.assertEqual(self.report_key().status_code, 200)
        key = RecoveryKey.objects.get()
        self.assertEqual((key.volume, key.key_id_short, key.current), ("C:", "1A2B3C4D", True))
        with connection.cursor() as cur:  # plaintext is nowhere in the table
            cur.execute("SELECT ciphertext FROM inventory_recoverykey")
            self.assertNotIn("123456", cur.fetchone()[0])

        page = self.client.get(f"/inventory/{self.device.pk}/").content.decode()
        self.assertIn("1A2B3C4D", page)
        self.assertNotIn(RECOVERY, page)

        bad = self.client.post(f"/inventory/recovery-keys/{key.pk}/reveal/", {"passphrase": "wrong", "reason": "#5300"})
        self.assertContains(bad, "Wrong passphrase")
        good = self.client.post(f"/inventory/recovery-keys/{key.pk}/reveal/", {"passphrase": PASSPHRASE, "reason": "#5300"})
        self.assertContains(good, RECOVERY)
        self.assertIn("no-store", good["Cache-Control"])
        self.assertEqual(list(RecoveryKeyAccess.objects.order_by("at").values_list("success", flat=True)), [False, True])

    def test_reason_required_and_lockout(self):
        self.report_key()
        key = RecoveryKey.objects.get()
        url = f"/inventory/recovery-keys/{key.pk}/reveal/"
        self.assertContains(self.client.post(url, {"passphrase": PASSPHRASE, "reason": ""}), "Say why")
        for _ in range(vault.MAX_FAILURES):
            self.client.post(url, {"passphrase": "wrong", "reason": "test"})
        self.assertContains(self.client.post(url, {"passphrase": PASSPHRASE, "reason": "test"}), "Too many")

    def test_rotated_key_kept_as_history_and_searchable(self):
        self.report_key()
        self.report_key(protector="{9F8E7D6C-1111-2222-3333-444455556666}")
        self.assertEqual(RecoveryKey.objects.count(), 2)
        self.assertFalse(RecoveryKey.objects.get(protector_id=PROTECTOR).current)
        self.assertContains(self.client.get("/inventory/?q=1a2b3c4d"), "L-ABC1234")
        self.assertNotContains(self.client.get("/inventory/?q=DEADBEEF"), "L-ABC1234")

    def test_change_passphrase_keeps_keys_readable(self):
        self.report_key()
        vault.change_passphrase(self.vault, PASSPHRASE, "a brand new long passphrase")
        key = RecoveryKey.objects.get()
        self.assertEqual(vault.reveal(key, "a brand new long passphrase", user=self.jordan, reason="t"), RECOVERY)
        with self.assertRaises(vault.WrongPassphrase):
            vault.reveal(key, PASSPHRASE, user=self.jordan, reason="t")

    def test_no_vault_means_agents_get_null(self):
        from inventory.models import Vault
        Vault.objects.all().delete()
        self.assertIsNone(self.post("checkin", {}).json()["vault"])

    def test_garbage_keys_are_ignored(self):
        self.post("report", {"bitlocker_keys": [{"drive": "C:", "protector_id": "x", "ciphertext": RECOVERY}]})
        self.assertFalse(RecoveryKey.objects.exists())

    def test_recovery_code_resets_passphrase_and_is_single_use(self):
        self.report_key()
        key = RecoveryKey.objects.get()
        self.assertRegex(self.code, r"^([A-Z2-9]{5}-){5}[A-Z2-9]{5}$")
        with self.assertRaises(vault.WrongRecoveryCode):
            vault.reset_with_recovery_code(self.vault, "AAAAA-AAAAA-AAAAA-AAAAA-AAAAA-AAAAA", "another long passphrase",
                                           user=self.jordan)
        # Typed sloppily: lower case, spaces instead of dashes.
        new_code = vault.reset_with_recovery_code(self.vault, self.code.lower().replace("-", " "),
                                                  "another long passphrase", user=self.jordan)
        self.assertNotEqual(new_code, self.code)
        self.assertEqual(vault.reveal(key, "another long passphrase", user=self.jordan, reason="t"), RECOVERY)
        with self.assertRaises(vault.WrongRecoveryCode):  # the used code is dead
            vault.reset_with_recovery_code(self.vault, self.code, "yet another passphrase!", user=self.jordan)
        vault.reset_with_recovery_code(self.vault, new_code, "yet another passphrase!", user=self.jordan)
        kinds = set(VaultEvent.objects.values_list("kind", flat=True))
        self.assertTrue({"created", "recovery_used", "recovery_failed", "recovery_generated"} <= kinds)

    def test_vault_page_shows_code_once(self):
        from inventory.models import Vault
        Vault.objects.all().delete()
        answer = self.client.post("/inventory/vault/", {"action": "create", "new": PASSPHRASE, "confirm": PASSPHRASE,
                                                        "written_down": "on"})
        self.assertEqual(answer.status_code, 302)  # a refresh doesn't send the form again
        self.assertContains(self.client.get("/inventory/vault/"), "it will not be shown again")
        self.assertNotContains(self.client.get("/inventory/vault/"), "it will not be shown again")
        page = self.client.post("/inventory/vault/", {"action": "regenerate", "old": "wrong"}, follow=True)
        self.assertContains(page, "current passphrase is wrong")
        self.assertNotContains(page, "it will not be shown again")
        page = self.client.post("/inventory/vault/", {"action": "regenerate", "old": PASSPHRASE}, follow=True)
        self.assertContains(page, "it will not be shown again")



@override_settings(DEBUG=False)  # Django filters only when DEBUG is off (as in production)
class SensitiveTests(TestCase):
    """Security review 2026-12-22: passphrases stay out of error reports."""

    def report(self, view, data, fail):
        import sys
        from unittest import mock

        from django.test import RequestFactory
        from django.views.debug import ExceptionReporter
        request = RequestFactory().post("/x/", data)
        request.user = User.objects.create_user("boss", role=User.Role.ADMIN)
        try:
            with mock.patch.object(vault, fail, side_effect=RuntimeError("boom")):
                view(request)
        except RuntimeError:
            return ExceptionReporter(request, *sys.exc_info()).get_traceback_text()
        self.fail("no error")

    def test_vault_page(self):
        from inventory import views
        text = self.report(views.vault_page, {"old": "hunter2-secret", "new": "brand-new-secret", "confirm": "x"},
                           "current")
        self.assertIn("boom", text)
        self.assertNotIn("hunter2-secret", text)
        self.assertNotIn("brand-new-secret", text)

    def test_helpers_hide_their_locals(self):
        import sys

        from django.views.debug import ExceptionReporter
        try:
            with mock_log():  # fails after the passphrase was used, in a frame that never sees it
                vault.create("a-long-enough-passphrase-xyz", None)
        except RuntimeError:
            frames = [f for f in ExceptionReporter(None, *sys.exc_info()).get_traceback_frames()
                      if f["filename"].endswith("inventory/vault.py")]
            self.assertTrue(frames)
            for frame in frames:
                self.assertNotIn("a-long-enough-passphrase-xyz", repr(frame["vars"]), frame["function"])
        else:
            self.fail("no error")


def mock_log():
    from unittest import mock
    return mock.patch.object(vault, "log", side_effect=RuntimeError("boom"))


class ChangeAttemptTests(TestCase):
    """Security review 2026-12-22: the vault pages' attempt limit, checked under the lock."""

    @classmethod
    def setUpTestData(cls):
        cls.boss = User.objects.create_user("boss2", role=User.Role.ADMIN)
        cls.vault, cls.code = vault.create(PASSPHRASE, cls.boss)

    def test_wrong_old_passphrases_lock_it_even_for_the_right_one(self):
        for _ in range(vault.MAX_FAILURES):
            with self.assertRaises(vault.WrongPassphrase):
                vault.change_passphrase(self.vault, "wrong one", "a brand new long passphrase", self.boss)
        with self.assertRaises(vault.TooManyAttempts):
            vault.change_passphrase(self.vault, PASSPHRASE, "a brand new long passphrase", self.boss)
        self.assertEqual(vault.vault_failures(self.boss), vault.MAX_FAILURES)  # each one logged
