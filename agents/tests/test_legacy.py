import base64
from urllib.parse import quote_plus

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import TestCase, override_settings

from agents.models import Agent, BlockedAgent
from inventory.models import Device

KEY = "c2FsdGVkLXNoYTEtb2YtdGhlLWNvZGU="

# Exactly what the agent's YamlSerializer produces (captured by running its
# own DLL): document markers, quoted numbers, "null" for missing values.
SOFTWARE_YAML = """---
- - name
  - vendor
  - version
  - install_date
- - 7-Zip 24.08 (x64)
  - Igor Pavlov
  - "24.08"
  - "20241105"
- - "Bob's \\"Tool\\": v2"
  - null
  - "1.10"
  - ""
...
"""
DISK_YAML = """---
- - name
  - description
  - file_system
  - free_space
  - size
- - "C:"
  - Local Fixed Disk
  - NTFS
  - "107374182400"
  - "511101108224"
- - "D:"
  - CD-ROM Disc
  - null
  - ""
  - ""
...
"""
COMPUTER_YAML = """---
name: L-TEST01
uuid: 4C4C4544-0000-1010-8000-B0C04F000001
manufacturer: Dell Inc.
model: Latitude 7450
serial_number: TEST01
operating_system: Microsoft Windows 11 Pro
version: 10.0.26100
memory: "17179869184"
processor_type: Intel(R) Core(TM) Ultra 7 165U
number_of_processors: "1"
ip_address: 10.1.2.3
current_user: CORP\\jordan.smith
last_boot_up_time: "2026-10-29 07:00:01"
bios_date: "2025-06-11 00:00:00"
...
"""


def letter_code(private_key, message):
    """What the agent sends: PKCS#1 v1.5 block type 1 with its private key
    (BouncyCastle's Pkcs1Encoding in private-key mode)."""
    numbers = private_key.private_numbers()
    n, d = numbers.public_numbers.n, numbers.d
    size = (n.bit_length() + 7) // 8
    data = message.encode()
    block = b"\x00\x01" + b"\xff" * (size - len(data) - 3) + b"\x00" + data
    return base64.b64encode(pow(int.from_bytes(block, "big"), d, n).to_bytes(size, "big")).decode()


def form(**fields):
    # The agent builds the body by hand and does not escape values that its
    # serializer already URL-encoded.
    return "&".join(f"{k}={v}" for k, v in fields.items())


@override_settings(LEGACY_AGENT_KEY=KEY, LEGACY_AGENT_PORT=62443, AGENT_AUTO_APPROVE_KNOWN_SERIAL=True)
class SpiceworksAgentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        cls.public_pem = cls.key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()

    def post(self, action, **fields):
        base = {"version": "10.0.6.0", "uuid": "TEST01", "name": "L-TEST01", "agent": "true"}
        body = form(**{**base, **fields})
        return self.client.post(f"/dataloader/{action}", body, content_type="application/x-www-form-urlencoded")

    def register(self, code=KEY):
        return self.post(
            "loaddata_central_register", url="http://localhost",
            letter_code=quote_plus(letter_code(self.key, code)), public_key=quote_plus(self.public_pem),
        )

    def scan(self):
        self.post("loaddata", assetName="L-TEST01", assetUUID="TEST01", dataType="Computer",
                  data=quote_plus(COMPUTER_YAML))
        return self.post("loaddata", assetName="L-TEST01", assetUUID="TEST01", dataType="All",
                         DA_Software=quote_plus(SOFTWARE_YAML), DA_Disk=quote_plus(DISK_YAML))

    def test_register_never_offers_an_upgrade_or_new_key(self):
        response = self.register()
        self.assertEqual(response.content.decode(), "Go!62443;Version=10.0.6")
        self.assertNotIn("Auth=", response.content.decode())

    def test_bad_letter_code_is_refused(self):
        self.assertEqual(self.register(code="wrong").content.decode(), "Fail: bad registration parameters")
        self.assertFalse(Agent.objects.exists())

    def test_unknown_pc_waits_for_approval_and_data_is_held(self):
        self.register()
        agent = Agent.objects.get(uid="TEST01")
        self.assertEqual(agent.status, Agent.Status.PENDING)
        self.assertEqual(self.scan().content.decode(), "Thanks!")
        self.assertFalse(Device.objects.exists())
        agent.refresh_from_db()
        self.assertEqual(agent.pending_snapshot["computer"]["hostname"], "L-TEST01")

        from agents.services import approve
        device = approve(agent)
        self.assertEqual(device.serial_number, "TEST01")
        self.assertEqual(device.memory_mb, 16384)
        self.assertEqual(device.disks.get().name, "C:")
        self.assertEqual(device.software.count(), 2)

    def test_known_serial_is_auto_approved_and_updates_the_device(self):
        device = Device.objects.create(hostname="l-test01", serial_number="TEST01", location="Front desk")
        self.register()
        self.scan()
        device.refresh_from_db()
        self.assertEqual(device.agents.get().status, Agent.Status.APPROVED)
        self.assertEqual(device.os_name, "Microsoft Windows 11 Pro")
        self.assertEqual(device.current_user, "CORP\\jordan.smith")
        self.assertEqual(device.location, "Front desk")  # tech fields untouched
        names = set(device.software.values_list("software__name", flat=True))
        self.assertEqual(names, {"7-Zip 24.08 (x64)", 'Bob\'s "Tool": v2'})
        self.assertEqual(str(device.software.get(software__name__startswith="7-Zip").install_date), "2024-11-05")

    def test_native_agent_owns_the_device(self):
        device = Device.objects.create(hostname="l-test01", serial_number="TEST01", os_name="Windows 11 Enterprise")
        Agent.objects.create(kind=Agent.Kind.NATIVE, uid="native-1", device=device, status=Agent.Status.APPROVED)
        self.register()
        self.assertEqual(self.scan().content.decode(), "Thanks!")
        device.refresh_from_db()
        self.assertEqual(device.os_name, "Windows 11 Enterprise")
        self.assertFalse(device.software.exists())
        legacy = device.agents.get(kind=Agent.Kind.SPICEWORKS)
        self.assertEqual(legacy.status, Agent.Status.APPROVED)
        self.assertEqual(legacy.pending_snapshot["computer"]["os_name"], "Microsoft Windows 11 Pro")

    def test_serial_alone_does_not_approve(self):
        device = Device.objects.create(hostname="FS01", serial_number="TEST01")
        self.register()  # says it's L-TEST01
        agent = Agent.objects.get(kind=Agent.Kind.SPICEWORKS)
        self.assertEqual((agent.status, agent.device), (Agent.Status.PENDING, None))
        self.scan()  # held for review, not applied
        device.refresh_from_db()
        self.assertFalse(device.software.exists())

    def test_blocked_and_queue_cap(self):
        BlockedAgent.objects.create(uid="TEST01")
        self.assertIn("disabled", self.register().content.decode())
        self.assertFalse(Agent.objects.exists())
        BlockedAgent.objects.all().delete()
        with override_settings(AGENT_MAX_PENDING=0):
            self.assertIn("too many", self.register().content.decode())
        self.assertFalse(Agent.objects.exists())

    def test_exception_reports_are_small(self):
        self.assertEqual(self.post("create_exception", trace="x" * 70000).content.decode(), "Thanks!")

    def test_data_from_unknown_uuid_triggers_rehandshake(self):
        response = self.post("loaddata", dataType="All", DA_Software=quote_plus(SOFTWARE_YAML))
        self.assertEqual(response.content.decode(), "Computer uuid 'TEST01' not found")

    def test_settings_require_a_known_agent(self):
        self.assertEqual(self.post("loaddata_central_settings").status_code, 401)
        self.register()
        response = self.post("loaddata_central_settings")
        self.assertEqual(response.status_code, 200)
        self.assertIn(":remote_agent_scan_interval:", response.content.decode())

    def test_heartbeat_scan_and_uninstall(self):
        Device.objects.create(hostname="l-test01", serial_number="TEST01")
        self.register()
        agent = Agent.objects.get()
        self.assertEqual(self.post("loaddata_agent_respond").content.decode(), "Go!62443")
        agent.scan_requested = True
        agent.save()
        self.assertEqual(self.post("loaddata_agent_respond").content.decode(), "scan_queued")
        self.scan()
        agent.refresh_from_db()
        self.assertFalse(agent.scan_requested)

        agent.status = Agent.Status.RETIRING
        agent.save()
        self.assertEqual(self.post("loaddata_agent_respond").content.decode(), "handshake")
        self.assertEqual(self.register().content.decode(), "uninstall!")
        agent.refresh_from_db()
        # Not done until it goes quiet: a lost reply gets the command again.
        self.assertEqual(agent.status, Agent.Status.RETIRING)
        sent = agent.uninstall_sent_at
        self.assertIsNotNone(sent)
        self.assertEqual(self.register().content.decode(), "uninstall!")
        agent.refresh_from_db()
        self.assertEqual(agent.uninstall_sent_at, sent)

        from datetime import timedelta
        from django.utils import timezone
        from agents.services import settle_uninstalls
        settle_uninstalls()
        self.assertEqual(Agent.objects.get().status, Agent.Status.RETIRING)  # heard from just now
        Agent.objects.update(last_contact_at=timezone.now() - timedelta(hours=2))
        settle_uninstalls()
        self.assertEqual(Agent.objects.get().status, Agent.Status.RETIRED)

        # It calls again after all: the uninstall didn't take. Tell it again.
        self.assertEqual(self.post("loaddata_agent_respond").content.decode(), "handshake")
        self.assertEqual(self.register().content.decode(), "uninstall!")
        self.assertEqual(Agent.objects.get().status, Agent.Status.RETIRING)

    def test_no_auto_update_download(self):
        self.assertEqual(self.client.get("/agent/Spiceworks%20TLS%20Agent.msi").status_code, 404)
