"""Hostile and malformed input, and requests racing a tech's actions."""
import gzip
import json
import tracemalloc
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from agents import legacy, services
from agents.models import Agent
from inventory.models import Device, Disk, NetworkAdapter, Software, SoftwareInstall

ENROLL_KEY = "enroll-me-please"
UUID = "4C4C4544-0000-1010-8000-B0C04F000001"


class Request:
    headers = {}
    META = {"REMOTE_ADDR": "10.0.0.9"}


@override_settings(AGENT_ENROLLMENT_KEY=ENROLL_KEY, AGENT_AUTO_APPROVE_KNOWN_SERIAL=True)
class Base(TestCase):
    def setUp(self):
        self.client = Client(raise_request_exception=False)
        self.device = Device.objects.create(hostname="REAL-PC", serial_number="SER123", smbios_uuid=UUID)
        self.legacy_agent = Agent.objects.create(
            kind=Agent.Kind.SPICEWORKS, uid="SER123", status=Agent.Status.APPROVED, device=self.device,
        )

    def enroll(self, uuid=UUID, serial="SER123", hostname="REAL-PC"):
        body = {"enrollment_key": ENROLL_KEY, "smbios_uuid": uuid, "serial_number": serial, "hostname": hostname}
        return self.client.post("/api/agent/v1/enroll", json.dumps(body), content_type="application/json")

    def loaddata(self, **form):
        body = urlencode({"uuid": "SER123", **form})
        return self.client.post("/dataloader/loaddata", body, content_type="application/x-www-form-urlencoded")


class GzipTests(Base):
    def post_gzip(self, blob):
        return self.client.post("/api/agent/v1/enroll", blob, content_type="application/json",
                                HTTP_CONTENT_ENCODING="gzip")

    def test_a_bomb_is_refused_without_expanding_it(self):
        blob = gzip.compress(b"\0" * (200 * 1024 * 1024))
        tracemalloc.start()
        response = self.post_gzip(blob)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertEqual(response.status_code, 400)
        self.assertLess(peak, 64 * 1024 * 1024)

    def test_truncated_and_bogus_gzip_are_bad_requests(self):
        self.assertEqual(self.post_gzip(gzip.compress(b'{"a": 1}')[:-6]).status_code, 400)
        self.assertEqual(self.post_gzip(b"not gzip").status_code, 400)

    def test_a_second_gzip_member_is_refused(self):
        body = json.dumps({"enrollment_key": ENROLL_KEY, "smbios_uuid": "ABC-1"}).encode()
        self.assertEqual(self.post_gzip(gzip.compress(body) + gzip.compress(b"{}")).status_code, 400)

    def test_ordinary_gzip_still_works(self):
        body = {"enrollment_key": ENROLL_KEY, "smbios_uuid": "ABC-1", "serial_number": "NEW"}
        self.assertEqual(self.post_gzip(gzip.compress(json.dumps(body).encode())).status_code, 200)

    def test_deeply_nested_json_is_a_bad_request(self):
        body = b'{"a":' + b"[" * 200000 + b"]" * 200000 + b"}"
        response = self.client.post("/api/agent/v1/enroll", body, content_type="application/json")
        self.assertEqual(response.status_code, 400)


class YamlTests(Base):
    def test_aliases_are_refused(self):
        bomb = "a0: &a0 [x, x]\n" + "".join(f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]\n" for i in range(1, 40))
        self.assertIsNone(legacy.load_rows(bomb))
        self.assertEqual(self.loaddata(dataType="All", DA_DesktopMonitor=bomb).status_code, 200)
        self.device.refresh_from_db()
        self.assertNotIn("monitors", self.device.facts or {})

    def test_deep_nesting_does_not_crash(self):
        self.assertIsNone(legacy.load_rows("[" * 100000))


class WipeTests(Base):
    def setUp(self):
        super().setUp()
        software = Software.objects.create(name="App", vendor="Vendor")
        SoftwareInstall.objects.create(device=self.device, software=software, version="1")
        Disk.objects.create(device=self.device, name="C:")
        NetworkAdapter.objects.create(device=self.device, name="Intel", mac_address="AA:BB")

    def assert_software_kept(self, **form):
        self.assertEqual(self.loaddata(dataType="All", **form).status_code, 200)
        install = self.device.software.get()
        self.assertEqual((install.software.name, install.software.vendor, install.version), ("App", "Vendor", "1"), form)

    def test_unusable_sections_leave_the_device_alone(self):
        for value in ("[", "", "   ", "just a string", "[]", "[[name, vendor]]", "foo: bar", "[[[name]], [value]]",
                      "[[name], [~], [null]]", 'name: "\\0"', '[[name], ["\\0 "]]'):
            self.assert_software_kept(DA_Software=value)

    def test_unusable_disks_and_adapters_leave_the_device_alone(self):
        self.assertEqual(self.loaddata(dataType="All", DA_Disk="[", DA_NetworkAdapter="[").status_code, 200)
        self.assertEqual(self.device.disks.get().name, "C:")
        self.assertEqual(self.device.adapters.get().mac_address, "AA:BB")
        self.assertEqual(self.loaddata(dataType="All", DA_Disk="[[name, size], [D:, null]]",
                                       DA_NetworkAdapter="[[speed], [100]]").status_code, 200)
        self.assertEqual(self.device.disks.get().name, "C:")
        self.assertEqual(self.device.adapters.get().mac_address, "AA:BB")

    def test_a_good_section_still_replaces_the_list(self):
        self.loaddata(dataType="All", DA_Software="[[name, vendor], [New, Vendor]]")
        self.assertEqual(self.device.software.get().software.name, "New")


class StaleSaveTests(Base):
    def native(self):
        return services.agent_for_token(self.enroll().json()["token"])

    def test_in_flight_touch_cannot_undo_a_revocation(self):
        stale = self.native()
        Agent.objects.filter(pk=stale.pk).update(status=Agent.Status.REVOKED, token_hash="")
        services.touch(stale, Request)
        fresh = Agent.objects.get(pk=stale.pk)
        self.assertEqual(fresh.status, Agent.Status.REVOKED)
        self.assertEqual(fresh.token_hash, "")
        self.assertIsNotNone(fresh.last_contact_at)

    def test_in_flight_report_cannot_undo_a_revocation(self):
        stale = self.native()
        Agent.objects.filter(pk=stale.pk).update(status=Agent.Status.REVOKED, token_hash="")
        services.receive_snapshot(stale, {"computer": {"hostname": "REAL-PC"}})
        fresh = Agent.objects.get(pk=stale.pk)
        self.assertEqual(fresh.status, Agent.Status.REVOKED)
        self.assertEqual(fresh.token_hash, "")

    def test_in_flight_touch_cannot_undo_an_approval(self):
        pending = Agent.objects.create(kind=Agent.Kind.SPICEWORKS, uid="PEND")
        stale = Agent.objects.get(pk=pending.pk)
        services.approve(Agent.objects.get(pk=pending.pk), device=self.device)
        services.touch(stale, Request)
        fresh = Agent.objects.get(pk=pending.pk)
        self.assertEqual(fresh.status, Agent.Status.APPROVED)
        self.assertEqual(fresh.device, self.device)

    def test_in_flight_touch_cannot_undo_an_uninstall_request(self):
        stale = Agent.objects.get(pk=self.legacy_agent.pk)
        Agent.objects.filter(pk=stale.pk).update(status=Agent.Status.RETIRING)
        services.touch(stale, Request)
        self.assertEqual(Agent.objects.get(pk=stale.pk).status, Agent.Status.RETIRING)

    def test_a_held_report_is_still_saved(self):
        pending = Agent.objects.create(kind=Agent.Kind.SPICEWORKS, uid="PEND")
        services.receive_snapshot(pending, {"computer": {"hostname": "NEW-NAME"}})
        fresh = Agent.objects.get(pk=pending.pk)
        self.assertEqual(fresh.pending_snapshot["computer"]["hostname"], "NEW-NAME")
        self.assertEqual(fresh.hostname, "NEW-NAME")


class AutoApproveTests(Base):
    def test_serial_alone_is_not_enough_when_the_device_has_a_uuid(self):
        self.assertEqual(self.enroll(uuid="ATTACKER").json()["status"], "pending")
        self.assertFalse(self.device.agents.filter(kind=Agent.Kind.NATIVE).exists())

    def test_the_real_pc_still_approves_itself(self):
        self.assertEqual(self.enroll(uuid=UUID.lower()).json()["status"], "approved")

    def test_a_device_without_a_uuid_still_goes_by_serial(self):
        Device.objects.create(hostname="OLD", serial_number="SER999")
        self.assertEqual(self.enroll(uuid="ANYTHING", serial="SER999", hostname="OLD").json()["status"], "approved")

    def test_a_spiceworks_report_cannot_change_the_uuid_or_serial(self):
        self.loaddata(dataType="Computer", data="name: NEWNAME\nuuid: ATTACKER\nserial_number: OTHER\n")
        self.device.refresh_from_db()
        self.assertEqual(self.device.smbios_uuid, UUID)
        self.assertEqual(self.device.serial_number, "SER123")
        self.assertEqual(self.device.hostname, "REAL-PC")  # nor the name (security review 2026-12-22)
        self.assertEqual(Agent.objects.get(kind=Agent.Kind.SPICEWORKS, device=self.device).hostname, "NEWNAME")

    def test_a_held_spiceworks_report_cannot_change_them_on_approval(self):
        pending = Agent.objects.create(kind=Agent.Kind.SPICEWORKS, uid="OTHER")
        services.receive_snapshot(pending, {"computer": {"hostname": "NEWNAME", "smbios_uuid": "ATTACKER",
                                                         "serial_number": "OTHER"}})
        services.approve(Agent.objects.get(pk=pending.pk), device=self.device)
        self.device.refresh_from_db()
        self.assertEqual(self.device.smbios_uuid, UUID)
        self.assertEqual(self.device.serial_number, "SER123")
        self.assertEqual(self.device.hostname, "REAL-PC")

    def test_a_spiceworks_report_can_still_fill_in_a_missing_uuid(self):
        Device.objects.filter(pk=self.device.pk).update(smbios_uuid="")
        self.loaddata(dataType="Computer", data=f"name: REAL-PC\nuuid: {UUID}\n")
        self.device.refresh_from_db()
        self.assertEqual(self.device.smbios_uuid, UUID)


class PendingEnrollmentTests(Base):
    def test_enrolling_again_cannot_replace_a_waiting_token(self):
        first = self.enroll(uuid="WAITING", serial="NOPE").json()["token"]
        second = self.enroll(uuid="WAITING", serial="NOPE", hostname="SOMEONE-ELSE").json()["token"]
        first_agent = services.agent_for_token(first)
        second_agent = services.agent_for_token(second)
        self.assertIsNotNone(first_agent)
        self.assertNotEqual(first_agent.pk, second_agent.pk)
        self.assertEqual(first_agent.hostname, "REAL-PC")

    def test_approving_one_clears_the_others_for_that_pc(self):
        first = services.agent_for_token(self.enroll(uuid="WAITING", serial="NOPE").json()["token"])
        second = services.agent_for_token(self.enroll(uuid="WAITING", serial="NOPE").json()["token"])
        services.approve(second)
        first.refresh_from_db()
        self.assertEqual(first.status, Agent.Status.REJECTED)
        self.assertEqual(first.token_hash, "")

    def test_a_row_with_no_token_cannot_be_approved(self):
        first = services.agent_for_token(self.enroll(uuid="WAITING", serial="NOPE").json()["token"])
        second_token = self.enroll(uuid="WAITING", serial="NOPE").json()["token"]
        second = services.agent_for_token(second_token)
        services.approve(second)
        self.client.force_login(get_user_model().objects.create_user("tech", role="admin"))
        response = self.client.post(f"/inventory/agents/{first.pk}/action/", {"action": "approve"})
        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        self.assertEqual(first.status, Agent.Status.REJECTED)
        second.refresh_from_db()
        self.assertEqual(second.status, Agent.Status.APPROVED)
        self.assertIsNotNone(services.agent_for_token(second_token))

    def test_a_row_with_a_token_can_still_be_approved_from_the_page(self):
        agent = services.agent_for_token(self.enroll(uuid="WAITING", serial="NOPE").json()["token"])
        self.client.force_login(get_user_model().objects.create_user("tech", role="admin"))
        self.client.post(f"/inventory/agents/{agent.pk}/action/", {"action": "approve", "device": "new"})
        agent.refresh_from_db()
        self.assertEqual(agent.status, Agent.Status.APPROVED)


class LegacyNetworkTests(Base):
    """Old Spiceworks agents' reports carry only the PC's serial, so where they may come from
    is limited (HELPDESK_LEGACY_ALLOW; private addresses by default). Review 2026-12-22."""

    def post_from(self, ip, **form):
        body = urlencode({"uuid": "SER123", **form})
        return self.client.post("/dataloader/loaddata", body, content_type="application/x-www-form-urlencoded",
                                REMOTE_ADDR=ip)

    def hostname_after(self, ip, name="FORGED"):
        self.post_from(ip, dataType="Computer", data=f"name: {name}\nmanufacturer: Evil\n")
        self.device.refresh_from_db()
        return self.device.manufacturer

    def test_private_addresses_by_default(self):
        self.assertEqual(self.post_from("8.8.8.8").status_code, 403)
        self.assertNotEqual(self.hostname_after("8.8.8.8"), "Evil")
        self.assertEqual(self.post_from("10.1.2.3").status_code, 200)
        self.assertEqual(self.hostname_after("10.1.2.3"), "Evil")

    def test_a_named_range_only(self):
        with override_settings(LEGACY_ALLOW="10.9.0.0/16, 203.0.113.7"):
            self.assertEqual(self.post_from("10.1.2.3").status_code, 403)  # the LAN isn't in it
            self.assertEqual(self.post_from("10.9.4.5").status_code, 200)
            self.assertEqual(self.post_from("203.0.113.7").status_code, 200)

    def test_any(self):
        with override_settings(LEGACY_ALLOW="any"):
            self.assertEqual(self.post_from("8.8.8.8").status_code, 200)

    def test_a_move_to_a_new_public_address_is_flagged(self):
        with override_settings(LEGACY_ALLOW="any"):
            self.post_from("10.1.2.3")
            self.post_from("10.1.2.99")  # DHCP on the LAN: normal
            self.legacy_agent.refresh_from_db()
            self.assertIsNone(self.legacy_agent.address_changed_at)
            self.post_from("8.8.4.4")
            self.legacy_agent.refresh_from_db()
            self.assertIsNotNone(self.legacy_agent.address_changed_at)
            self.assertEqual(self.legacy_agent.previous_ip, "10.1.2.99")


@override_settings(AGENT_ENROLLMENT_KEY=ENROLL_KEY)
class AutoApproveDefaultTests(Base):
    """Off unless an admin turns it on (security review 2026-12-22)."""

    def test_the_default_is_off(self):
        import os

        from config import settings as project  # the module itself: override_settings doesn't touch it
        if "HELPDESK_AGENT_AUTO_APPROVE_KNOWN_SERIAL" in os.environ:
            self.skipTest("set in this environment")
        self.assertFalse(project.AGENT_AUTO_APPROVE_KNOWN_SERIAL)

    @override_settings(AGENT_AUTO_APPROVE_KNOWN_SERIAL=False)
    def test_off_a_known_pc_waits(self):
        self.assertEqual(self.enroll().json()["status"], "pending")
