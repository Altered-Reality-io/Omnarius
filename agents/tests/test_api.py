import gzip
import json

from django.test import TestCase, override_settings

from agents.models import Agent, BlockedAgent
from inventory.models import Device

ENROLL_KEY = "enroll-me-please"
SNAPSHOT = {
    "computer": {"hostname": "L-NEW01", "serial_number": "NEW01", "os_name": "Windows 11 Pro",
                 "os_build": "26100.6899", "memory_mb": 32768, "last_boot_at": "2026-10-30T07:01:02-04:00"},
    "disks": [{"name": "C:", "file_system": "NTFS", "size_bytes": 511101108224, "free_bytes": 107374182400,
               "bitlocker": "On"}],
    "adapters": [{"name": "Intel Wi-Fi 7", "mac_address": "AA:BB:CC:DD:EE:FF", "ip_addresses": "10.1.2.9",
                  "dhcp_enabled": True}],
    "software": [{"name": "Microsoft Edge", "vendor": "Microsoft Corporation", "version": "141.0"},
                 {"name": "Splashtop Streamer", "version": "3.8.6.3", "install_date": "2026/10/22"}],
    "facts": {"tpm": {"present": True, "version": "2.0"}, "secure_boot": True},
}


@override_settings(AGENT_ENROLLMENT_KEY=ENROLL_KEY, AGENT_AUTO_APPROVE_KNOWN_SERIAL=True)
class NativeAgentTests(TestCase):
    def call(self, path, body, token=None, **extra):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.post(f"/api/agent/v1/{path}", json.dumps(body), content_type="application/json",
                                **headers, **extra)

    def enroll(self, key=ENROLL_KEY, uuid="1111-2222", serial="NEW01"):
        return self.call("enroll", {"enrollment_key": key, "smbios_uuid": uuid, "serial_number": serial,
                                    "hostname": "L-NEW01", "model": "Latitude 7450", "agent_version": "1.0.0"})

    def test_bad_enrollment_key(self):
        self.assertEqual(self.enroll(key="nope").status_code, 403)
        self.assertFalse(Agent.objects.exists())

    def test_new_pc_is_pending_until_approved(self):
        data = self.enroll().json()
        self.assertEqual(data["status"], "pending")
        token = data["token"]
        self.assertEqual(self.call("report", SNAPSHOT, token).json()["status"], "pending")
        self.assertFalse(Device.objects.exists())
        self.assertFalse(self.call("checkin", {}, token).json()["report_now"])

        from agents.services import approve
        device = approve(Agent.objects.get())
        self.assertEqual(device.os_build, "26100.6899")
        self.assertEqual(device.disks.get().bitlocker, "On")
        self.assertTrue(device.facts["secure_boot"])

    def test_known_serial_auto_approves_and_gzip_reports_apply(self):
        device = Device.objects.create(hostname="L-NEW01", serial_number="NEW01")
        token = self.enroll().json()["token"]
        body = gzip.compress(json.dumps(SNAPSHOT).encode())
        response = self.client.post("/api/agent/v1/report", body, content_type="application/json",
                                    HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_CONTENT_ENCODING="gzip")
        self.assertEqual(response.json()["status"], "approved")
        device.refresh_from_db()
        self.assertEqual(device.memory_mb, 32768)
        self.assertEqual(device.facts["tpm"]["version"], "2.0")
        self.assertEqual(str(device.software.get(software__name="Splashtop Streamer").install_date), "2026-10-22")
        self.assertEqual(device.adapters.get().dhcp_enabled, True)

    def test_nul_characters_are_dropped(self):
        # Real report: a registry value ending in \0 made PostgreSQL refuse the whole report.
        device = Device.objects.create(hostname="L-NEW01", serial_number="NEW01")
        token = self.enroll().json()["token"]
        snapshot = {**SNAPSHOT, "software": [{"name": "Odd App\x00", "vendor": "Acme\x00", "version": "1.2\x00"}],
                    "facts": {"note\x00": "a\x00b", "list": ["x\x00"]}}
        self.assertEqual(self.call("report", snapshot, token).status_code, 200)
        install = device.software.select_related("software").get()
        self.assertEqual((install.software.name, install.software.vendor, install.version), ("Odd App", "Acme", "1.2"))
        device.refresh_from_db()
        self.assertEqual(device.facts, {"note": "ab", "list": ["x"]})

    def test_reenrollment_needs_approval_and_revokes_the_old_token(self):
        Device.objects.create(hostname="L-NEW01", serial_number="NEW01")
        old = self.enroll().json()["token"]
        second = self.enroll(uuid="1111-2222").json()
        self.assertEqual(second["status"], "pending")
        self.assertEqual(self.call("checkin", {}, old).status_code, 200)  # old one still works...

        from agents.services import approve
        approve(Agent.objects.get(status=Agent.Status.PENDING))
        self.assertEqual(self.call("checkin", {}, old).status_code, 401)  # ...until the new one is approved
        self.assertEqual(self.call("checkin", {}, second["token"]).status_code, 200)

    def test_bad_token(self):
        token = self.enroll().json()["token"]
        agent_id = token.split(".")[0]
        self.assertEqual(self.call("checkin", {}, f"{agent_id}.forged").status_code, 401)
        self.assertEqual(self.call("checkin", {}, None).status_code, 401)


@override_settings(AGENT_ENROLLMENT_KEY=ENROLL_KEY, AGENT_MAX_PENDING=2, AGENT_MAX_PENDING_REPORT=2000,
                   AGENT_AUTO_APPROVE_KNOWN_SERIAL=True)
class PendingLimitTests(NativeAgentTests.__base__):
    call = NativeAgentTests.call
    enroll = NativeAgentTests.enroll

    def test_queue_cap_refuses_new_strangers_but_not_known_pcs(self):
        self.assertEqual(self.enroll(uuid="A", serial="X1").status_code, 200)
        self.assertEqual(self.enroll(uuid="B", serial="X2").status_code, 200)
        self.assertEqual(self.enroll(uuid="C", serial="X3").status_code, 429)
        self.assertEqual(Agent.objects.filter(status=Agent.Status.PENDING).count(), 2)
        # A PC we already know by serial approves itself, so the full queue doesn't stop it.
        Device.objects.create(hostname="L-KNOWN", serial_number="KNOWN1", smbios_uuid="K-UUID")
        data = self.enroll(uuid="K-UUID", serial="KNOWN1").json()
        self.assertEqual(data["status"], "approved")

    def test_pending_agent_cannot_park_a_huge_report(self):
        token = self.enroll(uuid="A", serial="X1").json()["token"]
        big = {"software": [{"name": f"App {i}", "version": "1.0"} for i in range(200)]}
        self.assertEqual(self.call("report", big, token=token).status_code, 413)
        self.assertIsNone(Agent.objects.get().pending_snapshot)
        self.assertEqual(self.call("report", {"computer": {"hostname": "L-NEW01"}}, token=token).status_code, 200)


@override_settings(AGENT_ENROLLMENT_KEY=ENROLL_KEY, AGENT_AUTO_APPROVE_KNOWN_SERIAL=True)
class RevokedAgentTests(TestCase):
    """The agent drops its token on a 401 and enrolls again by itself, so a revocation
    must not be undone by the serial auto-approval that first let it in."""
    call = NativeAgentTests.call
    enroll = NativeAgentTests.enroll

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.device = Device.objects.create(hostname="L-NEW01", serial_number="NEW01", smbios_uuid="1111-2222")
        self.client.force_login(get_user_model().objects.create_user("jordan", role="admin"))

    def action(self, agent, action):
        return self.client.post(f"/inventory/agents/{agent.pk}/action/", {"action": action})

    def test_first_enrollment_of_a_known_pc_still_approves_itself(self):
        self.assertEqual(self.enroll().json()["status"], "approved")

    def test_reenrollment_after_a_revocation_waits_for_a_tech(self):
        old = self.enroll().json()["token"]
        self.action(Agent.objects.get(), "revoke")
        self.assertEqual(self.call("checkin", {}, old).status_code, 401)

        again = self.enroll().json()
        self.assertEqual(again["status"], "pending")
        new = Agent.objects.get(status=Agent.Status.PENDING)
        self.assertEqual(self.call("checkin", {}, again["token"]).json()["status"], "pending")
        self.call("report", {"computer": {"hostname": "RENAMED"}}, again["token"])
        self.device.refresh_from_db()
        self.assertEqual(self.device.hostname, "L-NEW01")  # held, not applied

        self.action(new, "approve")
        new.refresh_from_db()
        self.assertEqual(new.status, Agent.Status.APPROVED)
        self.assertEqual(self.call("checkin", {}, again["token"]).json()["status"], "approved")
        self.assertEqual(self.call("checkin", {}, old).status_code, 401)

    def test_deleting_the_revoked_row_lets_the_pc_back_in_by_itself(self):
        self.enroll()
        agent = Agent.objects.get()
        self.action(agent, "revoke")
        self.action(agent, "delete")
        self.assertEqual(self.enroll().json()["status"], "approved")


@override_settings(AGENT_ENROLLMENT_KEY=ENROLL_KEY, AGENT_MAX_PENDING_REPORT=200)
class PendingSnapshotTotalTests(TestCase):
    """Held reports merge, so the cap is on what is held, not on each report."""
    call = NativeAgentTests.call
    enroll = NativeAgentTests.enroll

    def held(self):
        return Agent.objects.get().pending_snapshot

    def fact(self, token, key, size=60):
        return self.call("report", {"facts": {key: "x" * size}}, token)

    def test_small_reports_cannot_add_up_past_the_cap(self):
        token = self.enroll(uuid="A", serial="X1").json()["token"]
        self.assertEqual(self.fact(token, "a").status_code, 200)
        self.assertEqual(self.fact(token, "b").status_code, 200)
        kept = self.held()
        response = self.fact(token, "c")
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["error"], "report too large for a pending agent")
        self.assertEqual(self.held(), kept)  # what was held survives the refusal
        self.assertEqual(self.fact(token, "d").status_code, 413)
        self.assertLessEqual(len(json.dumps(self.held())), 200)

    def test_merges_that_stay_under_the_cap_still_work(self):
        token = self.enroll(uuid="A", serial="X1").json()["token"]
        self.fact(token, "a")
        self.fact(token, "b")
        self.assertEqual(self.fact(token, "a", size=10).status_code, 200)  # replacing a key shrinks it
        self.assertEqual(self.call("report", {"computer": {"hostname": "L-A"}}, token).status_code, 200)
        self.assertEqual(self.held(), {"facts": {"a": "x" * 10, "b": "x" * 60}, "computer": {"hostname": "L-A"}})

    def test_a_report_merges_into_what_is_stored_not_a_stale_copy(self):
        # Two requests that loaded the agent before either saved: the second must not
        # overwrite the first one's facts, nor slip past the cap counting only its own.
        from agents import services
        self.enroll(uuid="A", serial="X1")
        first, second = Agent.objects.get(), Agent.objects.get()
        services.receive_snapshot(first, {"facts": {"a": "x" * 60}})
        services.receive_snapshot(second, {"facts": {"b": "x" * 60}})
        self.assertEqual(set(self.held()["facts"]), {"a", "b"})
        with self.assertRaises(services.ReportTooLarge):
            services.receive_snapshot(Agent.objects.get(), {"facts": {"c": "x" * 60}})
        stale = Agent.objects.get()
        stale.pending_snapshot = None
        with self.assertRaises(services.ReportTooLarge):
            services.receive_snapshot(stale, {"facts": {"c": "x" * 60}})

    def test_approval_applies_a_report_held_after_the_page_was_loaded(self):
        from agents import services
        self.enroll(uuid="A", serial="X1")
        on_screen = Agent.objects.get()
        services.receive_snapshot(Agent.objects.get(), {"computer": {"hostname": "L-LATE", "os_name": "Windows 11"}})
        device = services.approve(on_screen)
        self.assertEqual(device.os_name, "Windows 11")
        self.assertIsNone(Agent.objects.get().pending_snapshot)


@override_settings(AGENT_ENROLLMENT_KEY=ENROLL_KEY, AGENT_AUTO_APPROVE_KNOWN_SERIAL=True)
class BlockTests(TestCase):
    """Revoke & block / Reject & block: a PC that keeps its agent installed is refused
    at enrollment instead of reappearing in the approval queue."""
    call = NativeAgentTests.call
    enroll = NativeAgentTests.enroll

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.tech = get_user_model().objects.create_user("jordan", role="admin")
        self.client.force_login(self.tech)

    def action(self, agent, action):
        return self.client.post(f"/inventory/agents/{agent.pk}/action/", {"action": action})

    def test_revoke_and_block_cuts_it_off_and_refuses_reenrollment(self):
        Device.objects.create(hostname="L-NEW01", serial_number="NEW01", smbios_uuid="1111-2222")
        token = self.enroll().json()["token"]
        agent = Agent.objects.get()
        self.action(agent, "block")
        agent.refresh_from_db()
        self.assertEqual(agent.status, Agent.Status.REVOKED)
        self.assertEqual(self.call("checkin", {}, token).status_code, 401)

        response = self.enroll(uuid="1111-2222")
        self.assertEqual(response.status_code, 403)
        self.enroll(uuid="1111-2222")
        self.assertEqual(Agent.objects.count(), 1)  # nothing new in the queue
        block = BlockedAgent.objects.get()
        self.assertEqual((block.uid, block.hostname, block.serial_number, block.blocked_by, block.attempts),
                         ("1111-2222", "L-NEW01", "NEW01", self.tech, 2))
        self.assertIsNotNone(block.last_attempt_at)

    def test_reject_and_block_also_clears_the_pcs_other_waiting_enrollments(self):
        self.enroll(uuid="aaaa-bbbb", serial="X1")
        self.enroll(uuid="AAAA-BBBB", serial="X1")
        first = Agent.objects.order_by("pk").first()
        self.action(first, "block")
        self.assertFalse(Agent.objects.filter(status=Agent.Status.PENDING).exists())
        self.assertEqual(self.enroll(uuid="aaaa-bbbb", serial="X1").status_code, 403)  # case doesn't matter

    def test_other_pcs_still_enroll(self):
        self.enroll(uuid="A", serial="X1")
        self.action(Agent.objects.get(), "block")
        self.assertEqual(self.enroll(uuid="B", serial="X2").json()["status"], "pending")

    def test_an_already_revoked_agent_can_be_blocked_and_unblocked(self):
        self.enroll(uuid="A", serial="X1")
        agent = Agent.objects.get()
        self.action(agent, "approve")
        self.action(agent, "revoke")
        page = self.client.get("/inventory/agents/?view=inactive").content.decode()
        self.assertIn('value="block"', page)
        self.action(agent, "block")
        self.assertEqual(self.enroll(uuid="A", serial="X1").status_code, 403)
        page = self.client.get("/inventory/agents/").content.decode()
        self.assertIn("Blocked PCs", page)

        self.client.post(f"/inventory/agents/blocked/{BlockedAgent.objects.get().pk}/unblock/")
        self.assertFalse(BlockedAgent.objects.exists())
        self.assertEqual(self.enroll(uuid="A", serial="X1").json()["status"], "pending")

    def test_spiceworks_agents_and_end_users_cannot_block(self):
        sw = Agent.objects.create(kind=Agent.Kind.SPICEWORKS, uid="SW1", status=Agent.Status.APPROVED)
        self.action(sw, "block")
        self.assertFalse(BlockedAgent.objects.exists())
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_user("pat"))
        self.enroll(uuid="A", serial="X1")
        self.action(Agent.objects.get(uid="A"), "block")
        self.assertFalse(BlockedAgent.objects.exists())
