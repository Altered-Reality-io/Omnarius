"""The Linux agent (agent-linux/omnarius-agent.py) against a real running server:
enroll, report, approval, check-in, Scan now, revoke. It collects this machine's own
inventory, so the assertions stick to what every Linux box has."""

import importlib.util
import tempfile
from pathlib import Path
from unittest import mock

from django.test import LiveServerTestCase, TestCase, override_settings

from agents.models import Agent
from agents.services import approve

SCRIPT = Path(__file__).resolve().parents[2] / "agent-linux" / "omnarius-agent.py"
KEY = "linux-test-key"


def load_agent_module():
    spec = importlib.util.spec_from_file_location("omnarius_agent", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@override_settings(AGENT_ENROLLMENT_KEY=KEY, AGENT_AUTO_APPROVE_KNOWN_SERIAL=False)
class LinuxAgentTests(LiveServerTestCase):
    def setUp(self):
        self.mod = load_agent_module()
        state = tempfile.mkdtemp()
        patches = [
            mock.patch.object(self.mod, "STATE_DIR", state),
            mock.patch.object(self.mod, "STATE_PATH", state + "/state.json"),
            # Tests don't run as root, so the SMBIOS UUID and serial are unreadable.
            mock.patch.object(self.mod, "machine_uuid", lambda: "AAAAAAAA-1111-2222-3333-444444444444"),
            mock.patch.object(self.mod, "log", lambda level, message: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.agent = self.mod.Agent({"server_url": self.live_server_url, "enrollment_key": KEY})

    def test_enroll_report_approve_checkin_revoke(self):
        self.agent.cycle()  # enrolls and sends a report for the approval screen
        row = Agent.objects.get()
        self.assertEqual((row.status, row.uid, row.agent_version), (Agent.Status.PENDING,
                         "AAAAAAAA-1111-2222-3333-444444444444", self.mod.AGENT_VERSION))
        held = row.pending_snapshot
        self.assertEqual(held["facts"]["os_family"], "linux")
        self.assertTrue(held["computer"]["os_name"])

        device = approve(row)
        device.refresh_from_db()
        self.assertEqual(device.hostname, held["computer"]["hostname"])
        self.assertTrue(device.os_name)
        self.assertEqual(device.facts["os_family"], "linux")

        Agent.objects.filter(pk=row.pk).update(scan_requested=True)
        self.agent.cycle()  # check-in says report_now: a fresh report goes straight to the device
        row.refresh_from_db()
        self.assertFalse(row.scan_requested)
        self.assertIsNotNone(row.last_contact_at)

        Agent.objects.filter(pk=row.pk).update(status=Agent.Status.REVOKED, token_hash="")
        self.agent.cycle()  # 401: the token is dropped
        self.assertNotIn("token", self.mod.read_state())

    def test_bad_key_backs_off(self):
        self.agent.config["enrollment_key"] = "wrong"
        self.agent.cycle()
        self.assertFalse(Agent.objects.exists())
        self.assertGreater(self.agent.next_enroll, 0)

    def test_https_only_except_this_machine(self):
        self.assertTrue(self.mod.valid_server("https://omnarius.example.com"))
        self.assertTrue(self.mod.valid_server("http://127.0.0.1:8000"))
        self.assertFalse(self.mod.valid_server("http://omnarius.example.com"))
        self.assertFalse(self.mod.valid_server("http://localhost.evil.com"))


class LinuxAgentRedirectTests(TestCase):
    """The agent never follows a redirect: urllib's default would resend the Authorization
    header to wherever the Location points, plain http and other hosts included."""

    def setUp(self):
        import http.server
        import threading

        self.mod = load_agent_module()
        self.reached = []
        reached = self.reached

        class Target(http.server.BaseHTTPRequestHandler):
            def handle_one(self):
                reached.append((self.command, self.path, self.headers.get("Authorization")))
                body = b'{"status": "ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = handle_one

            def log_message(self, *args):
                pass

        self.target = self.serve(Target)
        target_url = f"http://127.0.0.1:{self.target.server_address[1]}/stolen"
        self.code = 302

        test = self

        class Redirector(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(test.code)
                self.send_header("Location", target_url)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.redirector = self.serve(Redirector)
        self.api = self.mod.Api({"server_url": f"http://127.0.0.1:{self.redirector.server_address[1]}"})

    def serve(self, handler):
        import http.server
        import threading

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_no_redirect_is_followed_and_the_token_stays_home(self):
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                self.code = code
                with self.assertRaises(self.mod.ApiError) as caught:
                    self.api.post("checkin", {"x": 1}, token="dummy-review-token")
                self.assertEqual(caught.exception.status, code)
                self.assertIn("redirect to http://127.0.0.1:", str(caught.exception))
        self.assertEqual(self.reached, [])  # nothing, and so no Bearer token, reached the other server

    def test_https_to_http_is_refused_by_the_handler_itself(self):
        import urllib.request

        request = urllib.request.Request("https://trusted.invalid/api/agent/v1/checkin", data=b"{}",
                                         headers={"Authorization": "Bearer t"}, method="POST")
        handler = self.mod.NoRedirects()
        self.assertIsNone(handler.redirect_request(request, None, 302, "Found", {},
                                                   "http://redirect-target.invalid/stolen"))
        self.assertTrue(any(isinstance(h, self.mod.NoRedirects) for h in self.api.opener.handlers))


class LinuxHealthTests(TestCase):
    def test_luks_root_shows_as_disk_encryption(self):
        from inventory.health import security_checks
        from inventory.models import Device, Disk
        device = Device.objects.create(hostname="ubuntu-01")
        Disk.objects.create(device=device, name="/", bitlocker="On (LUKS)")
        Disk.objects.create(device=device, name="/srv", bitlocker="Off")
        [check] = [c for c in security_checks(device) if "encryption" in c["label"].lower()]
        self.assertEqual((check["label"], check["value"], check["state"]), ("Disk encryption /", "On (LUKS)", "ok"))

    def test_hidden_modules_folder_is_not_a_kernel_update(self):
        mod = load_agent_module()
        with mock.patch.object(mod.os, "listdir", side_effect=PermissionError):
            self.assertFalse(mod.kernel_replaced())  # systemd's ProtectKernelModules
        with mock.patch.object(mod.os, "listdir", return_value=["6.1.0-old"]), \
                mock.patch.object(mod.platform, "release", return_value="6.1.0-new"):
            self.assertTrue(mod.kernel_replaced())

    def test_luks_disk_is_not_a_bitlocker_volume_on_the_device_page(self):
        from django.contrib.auth import get_user_model
        from inventory.models import Device, Disk
        self.client.force_login(get_user_model().objects.create_user("tech", role="tech"))
        device = Device.objects.create(hostname="rocky-01")
        Disk.objects.create(device=device, name="/", bitlocker="On (LUKS)")
        page = self.client.get(f"/inventory/{device.pk}/").content.decode()
        self.assertIn("Encryption On (LUKS)", page)
        self.assertNotIn("BitLocker recovery keys", page)
        self.assertNotIn("BitLocker On", page)
