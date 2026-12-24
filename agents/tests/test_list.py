from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from agents.models import Agent
from inventory.models import Device


class AgentListIpTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user("tech", role="admin"))

    def agent(self, uid, device_ip, last_ip):
        device = Device.objects.create(hostname=uid, ip_address=device_ip)
        return Agent.objects.create(uid=uid, kind=Agent.Kind.NATIVE, status=Agent.Status.APPROVED,
                                    device=device, last_ip=last_ip)

    def test_vpn_laptop_shows_its_own_ip_and_the_vpn_address(self):
        self.agent("L-VPN", "192.168.4.63", "192.168.0.6")
        html = self.client.get("/inventory/agents/").content.decode()
        self.assertIn("192.168.4.63", html)
        self.assertIn("via 192.168.0.6", html)

    def test_office_pc_shows_one_address(self):
        self.agent("PC-OFFICE", "192.168.0.50", "192.168.0.50")
        html = self.client.get("/inventory/agents/").content.decode()
        self.assertIn("192.168.0.50", html)
        self.assertNotIn("via ", html)


class BothAgentsTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user("tech", role="admin"))

    def pc(self, name, native=True, sw=Agent.Status.APPROVED, reported=timedelta(hours=2)):
        device = Device.objects.create(hostname=name)
        if native:
            Agent.objects.create(uid=f"N-{name}", kind=Agent.Kind.NATIVE, status=Agent.Status.APPROVED, device=device,
                                 last_report_at=timezone.now() - reported if reported is not None else None)
        return Agent.objects.create(uid=f"S-{name}", kind=Agent.Kind.SPICEWORKS, status=sw, device=device,
                                    hostname=name)

    def test_filter_lists_only_pcs_with_both(self):
        self.pc("PC-BOTH")
        self.pc("PC-OLD", native=False)
        self.pc("PC-GONE", sw=Agent.Status.RETIRED)
        html = self.client.get("/inventory/agents/?view=both").content.decode()
        self.assertIn("PC-BOTH", html)
        self.assertNotIn("PC-OLD", html)
        self.assertNotIn("PC-GONE", html)
        self.assertIn("Uninstall Spiceworks on all 1", html)

    def test_bulk_uninstall_only_touches_pcs_with_both(self):
        both, old = self.pc("PC-BOTH"), self.pc("PC-OLD", native=False)
        self.client.post("/inventory/agents/uninstall-both/", {"agent": [both.pk, old.pk]})
        both.refresh_from_db(), old.refresh_from_db()
        self.assertEqual(both.status, Agent.Status.RETIRING)
        self.assertEqual(old.status, Agent.Status.APPROVED)

    def test_bulk_uninstall_needs_a_tech(self):
        agent = self.pc("PC-BOTH")
        self.client.force_login(get_user_model().objects.create_user("enduser", role="end_user"))
        self.client.post("/inventory/agents/uninstall-both/", {"agent": [agent.pk]})
        agent.refresh_from_db()
        self.assertEqual(agent.status, Agent.Status.APPROVED)

    def test_a_helpdesk_agent_that_stopped_reporting_does_not_count(self):
        stale = self.pc("PC-STALE", reported=timedelta(days=8))
        never = self.pc("PC-NEVER", reported=None)
        html = self.client.get("/inventory/agents/?view=both").content.decode()
        self.assertNotIn("PC-STALE", html)
        self.assertNotIn("PC-NEVER", html)
        self.client.post("/inventory/agents/uninstall-both/", {"agent": [stale.pk, never.pk]})
        stale.refresh_from_db(), never.refresh_from_db()
        self.assertEqual((stale.status, never.status), (Agent.Status.APPROVED, Agent.Status.APPROVED))

    def test_bulk_uninstall_only_touches_the_pcs_that_were_shown(self):
        shown, later = self.pc("PC-SHOWN"), self.pc("PC-LATER")
        self.client.post("/inventory/agents/uninstall-both/", {"agent": [shown.pk]})
        shown.refresh_from_db(), later.refresh_from_db()
        self.assertEqual((shown.status, later.status), (Agent.Status.RETIRING, Agent.Status.APPROVED))
