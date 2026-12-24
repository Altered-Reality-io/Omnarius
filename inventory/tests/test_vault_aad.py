"""Each vault opens with the associated data it was sealed with (Vault.aad)."""
from cryptography.hazmat.primitives import serialization
from django.test import TestCase

from accounts.models import User
from inventory import vault
from inventory.models import Vault

PASS = "correct horse battery staple"


class VaultAadTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("boss", role=User.Role.ADMIN)

    def test_new_vaults_use_the_neutral_value(self):
        v, _ = vault.create(PASS, self.admin)
        self.assertEqual(Vault.objects.get(pk=v.pk).aad, "omnarius-vault")
        vault.unlock(Vault.objects.get(pk=v.pk), PASS)

    def test_a_vault_sealed_before_the_field_still_opens(self):
        v, code = vault.create(PASS, self.admin)
        key = vault.unlock(v, PASS)
        # As an older install has it: sealed with the original fixed bytes.
        v.aad = "pmn-vault"
        v.kdf_salt, v.nonce, v.encrypted_private_key = vault._seal(key, PASS, b"pmn-vault")
        v.recovery_salt, v.recovery_nonce, v.recovery_encrypted_private_key = vault._seal(
            key, vault.normalize_code(code), b"pmn-vault")
        v.save()
        old = Vault.objects.get(pk=v.pk)
        self.assertEqual(serialization.load_pem_public_key(old.public_key.encode()).public_numbers(),
                         vault.unlock(old, PASS).public_key().public_numbers())
        vault.change_passphrase(old, PASS, PASS + "!", self.admin)
        vault.unlock(Vault.objects.get(pk=v.pk), PASS + "!")
        new_code = vault.reset_with_recovery_code(Vault.objects.get(pk=v.pk), code, PASS, self.admin)
        self.assertTrue(new_code)
        vault.unlock(Vault.objects.get(pk=v.pk), PASS)
        self.assertEqual(Vault.objects.get(pk=v.pk).aad, "pmn-vault")
        with self.assertRaises(vault.WrongPassphrase):
            Vault.objects.filter(pk=v.pk).update(aad="omnarius-vault")
            vault.unlock(Vault.objects.get(pk=v.pk), PASS)
