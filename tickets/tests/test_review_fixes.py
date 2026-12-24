"""Fixes from the 2026-11-11 production review (Codex): data that must survive admin
deletes, concurrent edits, bad agent input, rolled-back imports and spreadsheet export."""
import io
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.db.models import ProtectedError
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import User
from agents.ingest import apply_snapshot
from inventory import vault
from inventory.models import AssetType, Device, DeviceFile, RecoveryKey, RecoveryKeyAccess
from tickets import services
from tickets.models import Attachment, Ticket

PASSPHRASE = "correct horse battery staple"
PROTECTOR = "{1A2B3C4D-1111-2222-3333-444455556666}"


class RecoveryKeyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.jordan = User.objects.create_user("jordan", role=User.Role.TECH)
        cls.vault, cls.code = vault.create(PASSPHRASE, cls.jordan)
        cls.device = Device.objects.create(hostname="OLD-PC")

    def key(self, ciphertext=None, key_id=None):
        return RecoveryKey.objects.create(
            device=self.device, protector_id=PROTECTOR, last_seen_at="2026-11-11T12:00Z",
            ciphertext=ciphertext or vault.encrypt("111111-222222"), vault_key_id=key_id or self.vault.key_id)

    def test_device_with_keys_cannot_be_deleted_even_from_admin(self):
        self.key()
        with self.assertRaises(ProtectedError):
            self.device.delete()
        self.jordan.is_staff = self.jordan.is_superuser = True
        self.jordan.save()
        self.client.force_login(self.jordan)
        self.client.post(reverse("admin:inventory_device_delete", args=[self.device.pk]), {"post": "yes"})
        self.assertTrue(Device.objects.filter(pk=self.device.pk).exists())

    def test_garbage_ciphertext_is_not_stored_and_a_bad_stored_one_is_repaired(self):
        good = vault.encrypt("111111-222222")
        self.assertTrue(vault.ciphertext_ok(good, self.vault.key_id))
        self.assertFalse(vault.ciphertext_ok("A" * 100, self.vault.key_id))
        self.assertFalse(vault.ciphertext_ok(good, "someothervault"))

        apply_snapshot(self.device, {"bitlocker_keys": [
            {"drive": "C:", "protector_id": PROTECTOR, "ciphertext": "A" * 100, "key_id": self.vault.key_id}]})
        self.assertFalse(RecoveryKey.objects.exists())

        stored = self.key(ciphertext="A" * 100)  # from before the check
        apply_snapshot(self.device, {"bitlocker_keys": [
            {"drive": "C:", "protector_id": PROTECTOR, "ciphertext": good, "key_id": self.vault.key_id}]})
        stored.refresh_from_db()
        self.assertEqual(vault.reveal(stored, PASSPHRASE, user=self.jordan, reason="t"), "111111-222222")

    def test_unreadable_key_is_logged_and_does_not_count_toward_lockout(self):
        stored = self.key(ciphertext="A" * 100)
        for _ in range(vault.MAX_FAILURES + 1):
            with self.assertRaises(vault.UnreadableKey):
                vault.reveal(stored, PASSPHRASE, user=self.jordan, reason="t")
        self.assertEqual(RecoveryKeyAccess.objects.filter(success=False).count(), vault.MAX_FAILURES + 1)
        self.assertEqual(vault.failures(self.jordan), 0)

    def test_a_reason_that_looks_unreadable_still_counts(self):
        stored = self.key()
        for _ in range(vault.MAX_FAILURES):
            with self.assertRaises(vault.WrongPassphrase):
                vault.reveal(stored, "wrong", user=self.jordan, reason=vault.UNREADABLE + "ticket 1")
        with self.assertRaises(vault.TooManyAttempts):
            vault.reveal(stored, PASSPHRASE, user=self.jordan, reason="t")


class VaultRaceTests(TestCase):
    def test_a_stale_vault_object_cannot_undo_a_newer_change(self):
        jordan = User.objects.create_user("jordan", role=User.Role.TECH)
        v, _ = vault.create(PASSPHRASE, jordan)
        stale = vault.current()  # loaded by another request before the regenerate below
        new_code = vault.regenerate_recovery_code(v, PASSPHRASE, jordan)
        vault.change_passphrase(stale, PASSPHRASE, "a brand new passphrase", jordan)
        # The new recovery code still works: the passphrase change didn't write back the old one.
        vault.reset_with_recovery_code(vault.current(), new_code, "third passphrase here", jordan)
        with self.assertRaises(vault.WrongRecoveryCode):  # and a code works once
            vault.reset_with_recovery_code(stale, new_code, "fourth passphrase here", jordan)

    def test_failed_attempts_are_still_logged(self):
        jordan = User.objects.create_user("jordan", role=User.Role.TECH)
        v, _ = vault.create(PASSPHRASE, jordan)
        with self.assertRaises(vault.WrongPassphrase):
            vault.change_passphrase(v, "wrong one", "a brand new passphrase", jordan)
        self.assertEqual(vault.vault_failures(jordan), 1)


class StaleWriteTests(TestCase):
    def test_agent_report_keeps_a_techs_edit(self):
        device = Device.objects.create(hostname="PC1", model="Old")
        stale = Device.objects.get(pk=device.pk)  # the agent request loaded it
        Device.objects.filter(pk=device.pk).update(retired=True, purchase_order="PO-7")
        apply_snapshot(stale, {"computer": {"model": "OptiPlex 7090"}})
        device.refresh_from_db()
        self.assertEqual((device.retired, device.purchase_order, device.model), (True, "PO-7", "OptiPlex 7090"))

    def test_device_form_writes_only_what_the_tech_changed(self):
        jordan = User.objects.create_user("jordan", role=User.Role.TECH)
        self.client.force_login(jordan)
        device = Device.objects.create(hostname="PC1", ip_address="10.0.0.1", asset_type=AssetType.objects.get(name="Desktop"))
        page = self.client.get(reverse("device_edit", args=[device.pk]))
        form = page.context["form"]
        data = {}
        for bound in form:  # what the browser sends: each value plus its hidden initial copy
            value = bound.value()
            data[bound.html_name] = data[bound.html_initial_name] = "" if value is None else value
        data["purchase_order"] = "PO-9"
        Device.objects.filter(pk=device.pk).update(ip_address="10.0.0.99")  # agent, meanwhile
        self.client.post(reverse("device_edit", args=[device.pk]), data)
        device.refresh_from_db()
        self.assertEqual((device.purchase_order, device.ip_address), ("PO-9", "10.0.0.99"))

    def test_stale_ticket_update_keeps_someone_elses_change(self):
        jordan = User.objects.create_user("jordan", role=User.Role.TECH)
        riley = User.objects.create_user("riley", role=User.Role.TECH)
        ticket = Ticket.objects.create(summary="x", status=Ticket.Status.CLOSED)
        stale = Ticket.objects.get(pk=ticket.pk)  # mail processing loaded it
        services.update_ticket(ticket, jordan, assignee=riley)
        services.update_ticket(stale, None, status=Ticket.Status.OPEN)
        ticket.refresh_from_db()
        self.assertEqual((ticket.assignee, ticket.status), (riley, Ticket.Status.OPEN))


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class MediaTests(TestCase):
    def test_cleanup_skips_files_a_row_still_uses_and_finds_orphans(self):
        ticket = Ticket.objects.create(summary="x")
        kept = Attachment.objects.create(ticket=ticket, file=ContentFile(b"x", name="a.txt"), filename="a.txt")
        services.discard_files([kept.file.name])  # e.g. a restore brought the row back
        orphan = default_storage.save("attachments/999/left-over.pdf", ContentFile(b"y"))
        out = io.StringIO()
        call_command("cleanup_media", "--orphans", stdout=out)
        self.assertTrue(default_storage.exists(kept.file.name))
        self.assertIn(orphan, out.getvalue())
        self.assertTrue(default_storage.exists(orphan))
        call_command("cleanup_media", "--orphans", "--delete", stdout=io.StringIO())
        self.assertFalse(default_storage.exists(orphan))
        self.assertTrue(default_storage.exists(kept.file.name))

    def test_import_removes_the_files_it_saved_when_rolled_back(self):
        from tickets.management.commands.import_spiceworks import Command

        uploads = Path(tempfile.mkdtemp())
        (uploads / "Device" / "7").mkdir(parents=True)
        (uploads / "Device" / "7" / "1-warranty.pdf").write_bytes(b"pdf")
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE attachments (id INTEGER, attachable_id INTEGER, attachable_type TEXT, filename TEXT,
              description TEXT, content_type TEXT, user_id INTEGER, created_at TEXT);
            INSERT INTO attachments VALUES (1, 7, 'Device', 'warranty.pdf', '', 'application/pdf', NULL, NULL);
        """)
        cmd = Command(stdout=io.StringIO())
        cmd.src, cmd.uploads, cmd.stats, cmd.users, cmd.written = db, uploads, Counter(), {}, []
        cmd.tz = __import__("zoneinfo").ZoneInfo("America/New_York")
        cmd.devices = {7: Device.objects.create(hostname="PC7")}
        cmd.import_device_files()
        name = DeviceFile.objects.get().file.name
        self.assertTrue(default_storage.exists(name))
        cmd.remove_written()
        self.assertFalse(default_storage.exists(name))


class ExportTests(TestCase):
    def test_text_starting_with_equals_stays_text(self):
        from reports.export import excel

        class Col:
            key, label, kind, width = "summary", "Summary", "text", 20

        class Report:
            title, columns, has_state = '=HYPERLINK("http://x","click")', [Col], False

        book = load_workbook(io.BytesIO(excel(Report, [{"summary": "=1+1"}], "=2+2")))
        sheet = book.active
        for ref in ("A1", "A2", "A5"):
            self.assertEqual(sheet[ref].data_type, "s", ref)
        self.assertEqual(sheet["A5"].value, "=1+1")
