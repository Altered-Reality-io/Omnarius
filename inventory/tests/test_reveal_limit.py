"""BitLocker reveals: one person can reveal only so many different keys a day, and the
admins get a ticket halfway there and at the limit (agy review S6)."""
from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from inventory import vault
from inventory.models import Device, RecoveryKey, RecoveryKeyAccess
from tickets.models import Ticket

PASSPHRASE = "correct horse battery staple"


class RevealBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tech = User.objects.create_user("tech1", role=User.Role.TECH)
        cls.vault, _ = vault.create(PASSPHRASE, cls.tech)

    def key(self, n):
        device = Device.objects.create(hostname=f"PC-{n}")
        return RecoveryKey.objects.create(
            device=device, protector_id=f"{{1A2B3C4D-1111-2222-3333-{n:012d}}}", last_seen_at=timezone.now(),
            ciphertext=vault.encrypt(f"{n:06d}-222222"), vault_key_id=self.vault.key_id)

    def reveal(self, key, user=None, passphrase=PASSPHRASE):
        return vault.reveal(key, passphrase, user=user or self.tech, reason="ticket 1", ip="10.0.0.5")

    def alerts(self):
        return Ticket.objects.filter(source=Ticket.Source.SECURITY)


@override_settings(VAULT_REVEALS_PER_DAY=4)
class RevealLimitTests(RevealBase):

    def test_limit_on_different_keys(self):
        keys = [self.key(n) for n in range(5)]
        for k in keys[:4]:
            self.reveal(k)
        self.reveal(keys[0])  # the same key again doesn't count
        with self.assertRaises(vault.TooManyReveals):
            self.reveal(keys[4])
        other = User.objects.create_user("tech2", role=User.Role.TECH)
        self.assertTrue(self.reveal(keys[4], user=other))  # it's per person

    def test_admins_get_a_ticket_halfway_and_at_the_limit_once_each(self):
        keys = [self.key(n) for n in range(6)]
        self.reveal(keys[0])
        self.assertFalse(self.alerts().exists())
        self.reveal(keys[1])  # halfway (2 of 4)
        self.assertEqual(self.alerts().count(), 1)
        ticket = self.alerts().get()
        self.assertEqual(ticket.priority, Ticket.Priority.HIGH)
        self.assertIn("PC-0", ticket.description)
        self.assertIn("PC-1", ticket.description)
        self.reveal(keys[2])
        self.reveal(keys[3])
        self.assertEqual(self.alerts().count(), 1)  # not one per reveal
        for k in keys[4:]:
            with self.assertRaises(vault.TooManyReveals):
                self.reveal(k)
        self.assertEqual(self.alerts().count(), 2)
        self.assertIn("refused another (PC-4", self.alerts().get(summary__contains="limit reached").description)

    def test_wrong_passphrase_still_logged_and_counts_nothing_towards_the_limit(self):
        k = self.key(1)
        with self.assertRaises(vault.WrongPassphrase):
            self.reveal(k, passphrase="nope")
        self.assertTrue(RecoveryKeyAccess.objects.filter(success=False).exists())  # kept, not rolled back
        self.assertEqual(vault.keys_revealed(self.tech), set())

    def test_window_is_24_hours(self):
        keys = [self.key(n) for n in range(5)]
        for k in keys[:4]:
            self.reveal(k)
        RecoveryKeyAccess.objects.update(at=timezone.now() - timedelta(hours=25))
        self.assertTrue(self.reveal(keys[4]))

    def test_page_says_so(self):
        keys = [self.key(n) for n in range(5)]
        for k in keys[:4]:
            self.reveal(k)
        self.client.force_login(self.tech)
        response = self.client.post(reverse("recovery_key_reveal", args=[keys[4].pk]),
                                    {"passphrase": PASSPHRASE, "reason": "ticket 9"})
        self.assertContains(response, "revealed 4 different keys")
        self.assertNotContains(response, "000004-222222")


@override_settings(VAULT_REVEALS_PER_DAY=2)
class RevealReviewTests(RevealBase):
    """From the agy + codex review of c462431."""

    def test_every_refusal_is_logged_and_not_a_wrong_passphrase(self):
        keys = [self.key(n) for n in range(5)]
        self.reveal(keys[0])
        self.reveal(keys[1])
        for k in keys[2:]:
            with self.assertRaises(vault.TooManyReveals):
                self.reveal(k)
        refused = RecoveryKeyAccess.objects.filter(refused=True)
        self.assertEqual(sorted(a.recovery_key.device.hostname for a in refused), ["PC-2", "PC-3", "PC-4"])
        self.assertEqual(vault.failures(self.tech), 0)
        self.assertEqual(self.alerts().filter(summary__contains="limit reached").count(), 1)  # one ticket
