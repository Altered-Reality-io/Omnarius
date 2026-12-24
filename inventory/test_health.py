from django.test import SimpleTestCase

from inventory.health import secure_boot_cert_check

OLD = {"kek": [{"subject": "Microsoft Corporation KEK CA 2011"}],
       "db": [{"subject": "Microsoft Windows Production PCA 2011"}, {"subject": "Microsoft Corporation UEFI CA 2011"}]}
NEW = {"kek": OLD["kek"] + [{"subject": "Microsoft Corporation KEK 2K CA 2023"}],
       "db": OLD["db"] + [{"subject": "Windows UEFI CA 2023"}, {"subject": "Microsoft UEFI CA 2023"}]}


class SecureBootCertTests(SimpleTestCase):
    def test_states(self):
        self.assertEqual(secure_boot_cert_check(OLD)["state"], "warn")
        self.assertEqual(secure_boot_cert_check(OLD)["value"], "2011 only")
        partly = {"kek": OLD["kek"], "db": NEW["db"]}
        self.assertEqual(secure_boot_cert_check(partly)["value"], "Partly updated")
        self.assertIn("KEK 2023", secure_boot_cert_check(partly)["detail"])
        self.assertEqual(secure_boot_cert_check(NEW)["state"], "ok")
        self.assertEqual(secure_boot_cert_check({"kek": None, "db": None})["state"], "unknown")
