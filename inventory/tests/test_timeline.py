"""Updates and restarts: what agent 1.0.16+ reports, how ingest trims it, and the device page."""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models import User
from agents.ingest import TIMELINE_MAX_ROWS, apply_snapshot, clean_timelines
from inventory.health import TIMELINE_SHOWN, timeline, update_title
from inventory.models import Device

NOW = timezone.now().replace(microsecond=0)


def ago(days=0, hours=0, minutes=0):
    """UTC "Z" time this long before now (negative values: later)."""
    return (NOW - timedelta(days=days, hours=hours, minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


CU = "2026-12 Cumulative Update for Windows 11 (KB5050001)"
UPDATES = [
    {"at": ago(7), "title": CU, "kb": "KB5050001", "operation": "install", "result": "succeeded"},
    {"at": ago(8), "title": CU, "kb": "KB5050001", "operation": "install", "result": "failed", "hresult": "0x800F0922"},
    {"at": ago(19), "title": "Contoso driver", "operation": "uninstall", "result": "succeeded"},
]
EVENTS = [
    {"at": ago(7, minutes=-20), "kind": "restart",
     "detail": "Restart by NT AUTHORITY\\SYSTEM via TrustedInstaller.exe: Operating System: Upgrade (Planned)"},
    {"at": ago(7, minutes=-22), "kind": "start"},
    {"at": ago(11), "kind": "unexpected", "detail": "Restarted without shutting down cleanly"},
    {"at": ago(12), "kind": "sleep"},
    {"at": ago(12, hours=-1), "kind": "explode"},          # unknown kind: dropped
    {"at": "yesterday", "kind": "start"},                 # bad time: dropped
]


class CleanTimelinesTests(TestCase):
    def test_keeps_only_known_fields_and_caps_rows_and_text(self):
        facts = clean_timelines({
            "update_history": [{"at": ago(1), "title": "x" * 1000, "count": 3, "secret": "no"}] * 500 + ["junk"],
            "power_events": "not a list",
            "chassis": "Laptop",
        })
        self.assertEqual(len(facts["update_history"]), TIMELINE_MAX_ROWS)
        self.assertEqual(set(facts["update_history"][0]), {"at", "title", "count"})
        self.assertEqual(len(facts["update_history"][0]["title"]), 300)
        self.assertEqual(facts["power_events"], [])
        self.assertEqual(facts["chassis"], "Laptop")

    def test_bad_times_are_dropped_and_good_ones_made_utc(self):
        facts = clean_timelines({"power_events": [
            {"at": "2026-02-30T12:00:00Z", "kind": "start"},          # no such day
            {"at": "2026-12-21T00:00:00+99:99", "kind": "start"},     # no such offset
            {"at": "2026-12-21T08:00:00", "kind": "start"},           # no offset at all
            {"at": "2026-12-21T08:00:00-05:00", "kind": "start"},
        ]})
        self.assertEqual(facts["power_events"], [{"at": "2026-12-21T13:00:00+00:00", "kind": "start"}])

    def test_agents_cannot_set_or_wipe_office_history(self):
        device = Device.objects.create(hostname="PC-1", facts={"software_updates": [
            {"at": ago(2), "name": "Microsoft 365 Apps for business - en-us", "from": "1", "to": "2"}]})
        apply_snapshot(device, {"facts": {"software_updates": 42}})
        device.refresh_from_db()
        self.assertEqual(device.facts["software_updates"][0]["to"], "2")

    def test_ingest_stores_cleaned_rows(self):
        device = Device.objects.create(hostname="PC-1")
        apply_snapshot(device, {"facts": {"power_events": [{"at": "2026-12-14T03:32:00Z", "kind": "start", "pid": 4}, 7]}})
        device.refresh_from_db()
        self.assertEqual(device.facts["power_events"], [{"at": "2026-12-14T03:32:00+00:00", "kind": "start"}])


class TimelineTests(TestCase):
    def test_old_agents_have_no_timeline(self):
        self.assertIsNone(timeline(Device(hostname="PC-1", facts={"chassis": "Laptop"})))

    def test_reported_but_empty(self):
        self.assertEqual(timeline(Device(facts={"update_history": [], "power_events": []}))["rows"], [])

    def test_merged_newest_first_with_labels_and_summary(self):
        t = timeline(Device(facts={"update_history": UPDATES, "power_events": EVENTS}))
        self.assertEqual([r["label"] for r in t["rows"]], [
            "Started", "Restart requested", "Update installed", "Update failed",
            "Unexpected shutdown", "Sleep", "Uninstalled",
        ])
        failed = t["rows"][3]
        self.assertEqual((failed["pill"], failed["detail"]), ("bad", CU + " (error 0x800F0922)"))
        self.assertEqual(t["summary"], "1 update failed · 1 crash or unexpected shutdown")
        self.assertEqual(t["more"], [])

    def test_stored_junk_never_breaks_the_page(self):
        t = timeline(Device(facts={
            "update_history": [{"at": "2026-02-30T00:00:00Z", "title": "x"}, {"at": ago(1), "title": 5, "result": ["x"]}, 7],
            "power_events": {"not": "a list"},
            "software_updates": 42,
        }))
        self.assertEqual([r["detail"] for r in t["rows"]], ["5"])

    def test_only_the_last_30_days(self):
        t = timeline(Device(facts={
            "power_events": [{"at": ago(40), "kind": "start"}, {"at": ago(2), "kind": "start"}],
            "software_updates": [{"at": ago(45), "name": "Microsoft 365 Apps", "from": "1", "to": "2"}],
        }))
        self.assertEqual(len(t["rows"]), 1)

    def test_repeated_updates_collapse_to_the_newest_with_a_count(self):
        store = [{"at": ago(hours=h), "title": "9NRZT3Q9R3DL-Microsoft.WindowsAppRuntime.2",
                  "operation": "install", "result": "succeeded"} for h in range(1, 11)]
        store[-1]["count"] = "5"                             # already collapsed by a 1.0.17 agent
        t = timeline(Device(facts={"update_history": store + UPDATES[:1]}))
        self.assertEqual([r["detail"] for r in t["rows"]], [
            "Store app: Windows App Runtime (framework for modern apps) ×14", CU])
        self.assertEqual(t["rows"][0]["at"], parse_datetime(ago(hours=1)))

    def test_pending_restart_only_when_it_fits(self):
        update = {"at": ago(1), "title": "2026-12 Security Update (KB5135566)", "result": "in progress", "hresult": "0x00240005"}
        booted = NOW - timedelta(days=2)
        pending = timeline(Device(last_boot_at=booted, facts={"update_history": [update], "pending_reboot": True}))["rows"][0]
        # 0x00240005 (reboot required) is a success code, not shown as an error.
        self.assertEqual((pending["label"], pending["pill"], pending["detail"]),
                         ("Pending restart", "waiting", "2026-12 Security Update (KB5135566)"))
        no_reboot = timeline(Device(facts={"update_history": [update]}))["rows"][0]
        self.assertEqual(no_reboot["label"], "Update in progress")
        before_boot = timeline(Device(last_boot_at=NOW, facts={"update_history": [update], "pending_reboot": True}))["rows"][0]
        self.assertEqual(before_boot["label"], "Update in progress")
        finished = dict(update, at=ago(hours=1), result="succeeded")
        rows = timeline(Device(facts={"update_history": [update, finished], "pending_reboot": True}))["rows"]
        self.assertEqual([r["label"] for r in rows], ["Update installed", "Update in progress"])

    def test_restart_request_labels(self):
        def label(detail):
            return timeline(Device(facts={"power_events": [{"at": ago(1), "kind": "restart", "detail": detail}]}))["rows"][0]["label"]
        self.assertEqual(label("Power off by CORP\\someone via StartMenuExperienceHost.exe: Other (Unplanned)"), "Shutdown requested")
        self.assertEqual(label("Restart by NT AUTHORITY\\SYSTEM via TrustedInstaller.exe"), "Restart requested")
        self.assertEqual(label("Ausschalten von CORP\\jemand"), "Restart or shutdown requested")

    def test_one_crash_logging_several_records_counts_once(self):
        events = [{"at": ago(3, minutes=m), "kind": k} for m, k in ((0, "crash"), (1, "unexpected"), (2, "unexpected"))]
        events.append({"at": ago(9), "kind": "unexpected"})
        self.assertEqual(timeline(Device(facts={"power_events": events}))["summary"], "2 crashes or unexpected shutdowns")

    def test_long_timelines_fold_the_rest(self):
        events = [{"at": ago(d), "kind": "start"} for d in range(1, 21)]
        t = timeline(Device(facts={"power_events": events}))
        self.assertEqual((len(t["rows"]), len(t["more"])), (TIMELINE_SHOWN, 20 - TIMELINE_SHOWN))
        self.assertEqual(t["summary"], "")


class StoreAndOfficeTests(TestCase):
    def test_store_titles_get_their_app_names(self):
        self.assertEqual(update_title("9NRZT3Q9R3DL-Microsoft.WindowsAppRuntime.2"),
                         ("Store app: Windows App Runtime (framework for modern apps)",
                          "9NRZT3Q9R3DL-Microsoft.WindowsAppRuntime.2"))
        self.assertEqual(update_title("XP8BT8DW290MPQ-MSTeams")[0], "XP8BT8DW290MPQ-MSTeams")  # not 12 chars
        self.assertEqual(update_title("9WZDNCRD29V9-MSTeams")[0], "Store app: Microsoft Teams")
        self.assertEqual(update_title("9WZDNCRFJ3PS-Contoso.Thing")[0], "Store app: Contoso.Thing")
        self.assertEqual(update_title(CU)[0], CU)

    def office(self, *versions):
        return [{"name": "Microsoft 365 Apps for business - en-us", "version": v} for v in versions]

    def test_click_to_run_office_version_change_is_noted(self):
        device = Device.objects.create(hostname="PC-1")
        french = {"name": "Microsoft 365 Apps for business - fr-fr"}
        msi = {"name": "Microsoft Office Professional Plus 2016"}
        apply_snapshot(device, {"software": self.office("16.0.19029.20208") + [
            dict(french, version="16.0.19029.20208"), dict(msi, version="16.0.4266.1001")]})
        apply_snapshot(device, {"software": self.office("16.0.19127.20000") + [
            dict(french, version="16.0.19127.20000"), dict(msi, version="16.0.5000.1")]})
        apply_snapshot(device, {"software": self.office("16.0.19127.20000")})     # no change: nothing new
        device.refresh_from_db()
        updates = device.facts["software_updates"]
        self.assertEqual([(u["name"], u["from"], u["to"]) for u in updates],
                         [("Microsoft 365 Apps for business - en-us", "16.0.19029.20208", "16.0.19127.20000")])
        row = timeline(device)["rows"][0]
        self.assertEqual(row["label"], "Office updated")
        self.assertIn("16.0.19029.20208 → 16.0.19127.20000", row["detail"])

    def test_a_second_listed_version_is_not_an_update_every_report(self):
        device = Device.objects.create(hostname="PC-1")
        for _ in range(3):
            apply_snapshot(device, {"software": self.office("16.0.1", "16.0.2")})
        device.refresh_from_db()
        self.assertNotIn("software_updates", device.facts or {})

    def test_old_office_rows_are_pruned_without_a_new_update(self):
        device = Device.objects.create(hostname="PC-1", facts={"software_updates": [
            {"at": ago(45), "name": "Microsoft 365 Apps for business - en-us", "from": "1", "to": "2"},
            {"at": ago(5), "name": "Microsoft 365 Apps for business - en-us", "from": "2", "to": "3"}]})
        apply_snapshot(device, {"software": self.office("3")})
        device.refresh_from_db()
        self.assertEqual([u["to"] for u in device.facts["software_updates"]], ["3"])


class DevicePageTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("jordan", role=User.Role.TECH))

    def test_section_shows_when_reported(self):
        device = Device.objects.create(hostname="PC-1", facts={"update_history": UPDATES, "power_events": EVENTS})
        page = self.client.get(reverse("device", args=[device.pk])).content.decode()
        self.assertIn("Updates &amp; restarts", page)
        self.assertIn("1 update failed", page)
        self.assertIn("TrustedInstaller.exe", page)

    def test_agent_text_is_escaped(self):
        device = Device.objects.create(hostname="PC-1", facts={"update_history": [
            {"at": ago(1), "title": '9WZDNCRFJ3PS-"><script>x()</script>', "result": "succeeded"},
            {"at": ago(2), "title": "<b>bold</b>", "result": "succeeded"}]})
        page = self.client.get(reverse("device", args=[device.pk])).content.decode()
        self.assertNotIn("<script>x()", page)
        self.assertNotIn("<b>bold</b>", page)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", page)

    def test_section_hidden_for_older_agents(self):
        device = Device.objects.create(hostname="PC-2", facts={"chassis": "Laptop"})
        page = self.client.get(reverse("device", args=[device.pk])).content.decode()
        self.assertNotIn("Updates &amp; restarts", page)
