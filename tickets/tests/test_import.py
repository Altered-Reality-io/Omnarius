import sqlite3
import tempfile
from pathlib import Path

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase


class ImportSourceTests(TestCase):
    def test_wal_mode_database_is_refused_with_instructions(self):
        path = Path(tempfile.mkdtemp()) / "spiceworks_prod.db"
        db = sqlite3.connect(path)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE users (id INTEGER)")
        db.close()
        with self.assertRaisesMessage(CommandError, "PRAGMA journal_mode=DELETE"):
            call_command("import_spiceworks", str(path), "--dry-run")


class DeletedDevicesTests(TestCase):
    """Devices Spiceworks deleted come back retired, so their files have a home."""

    def run_import(self):
        from collections import Counter
        from zoneinfo import ZoneInfo

        from tickets.management.commands.import_spiceworks import Command

        cmd = Command()
        cmd.src = self.db
        cmd.tz, cmd.stats, cmd.devices = ZoneInfo("America/New_York"), Counter(), dict(self.live)
        cmd.import_deleted_devices()
        self.cmd = cmd
        return cmd.devices

    def setUp(self):
        from inventory.models import Device

        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE activities (id INTEGER, action TEXT, info TEXT, created_at TEXT);
            CREATE TABLE deleted_devices (id INTEGER, name TEXT, manufacturer TEXT, model TEXT, deleted_on TEXT);
            CREATE TABLE attachments (id INTEGER, attachable_id INTEGER, attachable_type TEXT, filename TEXT, created_at TEXT);
            -- deleted_devices.id 5 is ALSO a live device id: the sequences are unrelated
            INSERT INTO deleted_devices VALUES (5, 'd-abc1234', 'Dell', 'OptiPlex 5040', '2026-07-10 15:26:58');
            INSERT INTO deleted_devices VALUES (6, 'OLDPC', 'HP', 'dc7900', '2016-03-01 10:00:00');
            INSERT INTO activities VALUES (1, 'device_destroyed',
              '--- ' || char(10) || ':by: Riley O.' || char(10) || ':device_id: 861' || char(10)
              || ':device_name: d-abc1234' || char(10) || ':device_type: Desktop' || char(10),
              '2026-07-10 15:26:58');
            INSERT INTO attachments VALUES (1, 861, 'Device', 'ITH_150101A.pdf', '2015-01-01');
            INSERT INTO attachments VALUES (2, 296, 'Device', 'ITH_111811A.pdf', '2011-11-18');
            INSERT INTO attachments VALUES (3, 5, 'Device', 'live.pdf', '2020-01-01');
        """)
        self.live = {5: Device.objects.create(hostname="LIVE-5", spiceworks_id=5)}

    def test_three_sources(self):
        from inventory.models import Device

        devices = self.run_import()
        logged = devices[861]
        self.assertEqual((logged.hostname, logged.model, logged.retired, str(logged.retired_at), logged.retired_notes),
                         ("d-abc1234", "OptiPlex 5040", True, "2026-07-10", "Deleted in Spiceworks by Riley O."))
        self.assertEqual(Device.objects.get(spiceworks_id=-6).hostname, "OLDPC")  # only in deleted_devices
        self.assertIn("ITH_111811A.pdf", devices[296].notes)  # remembered only by its file
        self.assertFalse(Device.objects.get(spiceworks_id=5).retired)  # the live device is untouched
        self.assertEqual(self.cmd.deleted_devices[5].hostname, "d-abc1234")  # for ticket links

        self.run_import()  # re-import is idempotent
        self.assertEqual(Device.objects.filter(retired=True).count(), 3)


class DeviceNotesTests(TestCase):
    """The Spiceworks Notes tab (its notes table) becomes a dated note on the asset."""

    def setUp(self):
        from accounts.models import User
        from inventory.models import Device, DeviceNote

        self.path = Path(tempfile.mkdtemp()) / "spiceworks_prod.db"
        db = sqlite3.connect(self.path)
        db.executescript("""
            CREATE TABLE notes (id INTEGER, user_id INTEGER, created_at TEXT, body TEXT, noteable_id INTEGER,
                                noteable_type TEXT, updated_at TEXT);
            INSERT INTO notes VALUES (611, 7, '2022-10-21 09:00:00',
              '2022-10-21 - This unit is a lease.' || char(13) || char(10) || '2023-03-20 - MAC: 00-1b',
              1171, 'Device', '2026-10-07 12:19:59');
            INSERT INTO notes VALUES (612, 7, '2020-01-01', 'Software note', 3, 'Software', '2020-01-01');
            INSERT INTO notes VALUES (613, 7, '2020-01-01', 'Gone device', 999, 'Device', '2020-01-01');
        """)
        db.commit()
        db.close()
        self.riley = User.objects.create_user("riley", spiceworks_id=7, display_name="Riley")
        self.device = Device.objects.create(hostname="POSTAGE01", spiceworks_id=1171, notes="Postage Machine & Meter")
        self.mine = DeviceNote.objects.create(device=self.device, text="Ran 2 cleaning cycles", by=self.riley)

    def test_notes_only_brings_the_log_and_leaves_the_rest(self):
        from inventory.models import DeviceNote

        call_command("import_spiceworks", str(self.path), "--notes-only", stdout=open("/dev/null", "w"))
        note = DeviceNote.objects.get(spiceworks_id=611)
        self.assertEqual((note.device, note.by, note.text),
                         (self.device, self.riley, "2022-10-21 - This unit is a lease.\n2023-03-20 - MAC: 00-1b"))
        self.assertEqual(note.at.date().isoformat(), "2026-10-07")
        self.assertEqual(list(self.device.note_log.all()), [self.mine, note])  # newest first, ours kept
        self.device.refresh_from_db()
        self.assertEqual(self.device.notes, "Postage Machine & Meter")

        call_command("import_spiceworks", str(self.path), "--notes-only", stdout=open("/dev/null", "w"))
        self.assertEqual(DeviceNote.objects.count(), 2)  # re-run: no duplicates

    def test_dry_run_keeps_nothing(self):
        from inventory.models import DeviceNote

        call_command("import_spiceworks", str(self.path), "--notes-only", "--dry-run", stdout=open("/dev/null", "w"))
        self.assertFalse(DeviceNote.objects.filter(spiceworks_id=611).exists())


class LicensePCsTests(TestCase):
    """Spiceworks kept which key a PC used on the installed copy; --license-pcs-only links them."""

    def test_links_keys_to_pcs_and_adds_only(self):
        from inventory.models import Device, SoftwareLicense

        path = Path(tempfile.mkdtemp()) / "spiceworks_prod.db"
        db = sqlite3.connect(path)
        db.executescript("""
            CREATE TABLE software_installations (id INTEGER, software_id INTEGER, computer_id INTEGER,
                                                 software_license_id INTEGER);
            INSERT INTO software_installations VALUES (1, 9, 101, 7);
            INSERT INTO software_installations VALUES (2, 9, 102, 7);
            INSERT INTO software_installations VALUES (3, 8, 101, 7);  -- same pair twice
            INSERT INTO software_installations VALUES (4, 9, 103, NULL);
            INSERT INTO software_installations VALUES (5, 9, 999, 7);  -- a PC not imported
        """)
        db.commit()
        db.close()
        lic = SoftwareLicense.objects.create(key="K", spiceworks_id=7, notes="edited since")
        mine = Device.objects.create(hostname="MINE")
        lic.devices.add(mine)
        a, b, _ = (Device.objects.create(hostname=h, spiceworks_id=i) for h, i in (("A", 101), ("B", 102), ("C", 103)))
        for _ in range(2):  # re-run: no duplicates
            call_command("import_spiceworks", str(path), "--license-pcs-only", stdout=open("/dev/null", "w"))
        lic.refresh_from_db()
        self.assertEqual(sorted(d.hostname for d in lic.devices.all()), ["A", "B", "MINE"])
        self.assertEqual(lic.notes, "edited since")


class UploadPathTests(SimpleTestCase):
    """Security review 2026-12-22: file paths from the Spiceworks database stay inside --uploads."""

    def setUp(self):
        import tempfile
        from collections import Counter
        from pathlib import Path

        from tickets.management.commands.import_spiceworks import Command
        self.root = Path(tempfile.mkdtemp())
        (self.root / "Ticket" / "7").mkdir(parents=True)
        (self.root / "Ticket" / "7" / "ok.txt").write_text("hi")
        self.outside = Path(tempfile.mkdtemp()) / "secret.txt"
        self.outside.write_text("secret")
        (self.root / "Ticket" / "7" / "link.txt").symlink_to(self.outside)
        self.cmd = Command()
        self.cmd.uploads, self.cmd.stats = self.root, Counter()

    def test_inside(self):
        self.assertEqual(self.cmd.upload_path("Ticket", 7, "ok.txt"), (self.root / "Ticket/7/ok.txt").resolve())
        self.assertEqual(self.cmd.upload_path("Ticket", 7, "C:\\old\\place\\ok.txt").name, "ok.txt")

    def test_outside_is_refused(self):
        for owner, name in ((7, ".."), ("../../etc", "passwd"), (7, "link.txt"), ("7/../..", "x"), (7, "")):
            with self.subTest(owner=owner, name=name):
                self.assertIsNone(self.cmd.upload_path("Ticket", owner, name))
        self.assertEqual(self.cmd.stats["files with an unsafe path skipped"], 5)

    def test_display_name(self):
        from tickets.management.commands.import_spiceworks import display_name
        self.assertEqual(display_name("..\\..\\evil\x00.exe"), "evil.exe")
        self.assertEqual(len(display_name("a" * 400)), 255)
        self.assertEqual(display_name(None), "attachment")
