"""The Licenses page: keys grouped by title, seats against installs, keys hidden until shown
(and every showing logged)."""
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from inventory import licenses
from inventory.models import Device, LicenseKeyAccess, Software, SoftwareInstall, SoftwareLicense

KEY = "ABCDE-FGHIJ-KLMNO-PQRST-7RQ4P"


class LicenseTests(TestCase):
    def setUp(self):
        self.tech = User.objects.create_user("tech1", role=User.Role.TECH)
        self.client.force_login(self.tech)
        self.snagit = Software.objects.create(name="Snagit 2018", vendor="TechSmith")
        self.win = Software.objects.create(name="Windows 11 Pro", vendor="Microsoft")

    def lic(self, software, seats=1, **kw):
        lic = SoftwareLicense.objects.create(key=kw.pop("key", KEY), seat_limit=seats, **kw)
        lic.software.set(software)
        return lic

    def pc(self, name, software=(), os_name="", retired=False):
        d = Device.objects.create(hostname=name, os_name=os_name, retired=retired)
        for s in software:
            SoftwareInstall.objects.create(device=d, software=s)
        return d

    def group(self, title, show="active"):
        return next(g for g in licenses.groups(show) if g.title == title)

    def test_seats_against_installs(self):
        self.lic([self.snagit], seats=1)
        self.lic([self.snagit], seats=1)
        for n in range(3):
            self.pc(f"PC-{n}", [self.snagit])
        self.pc("OLD", [self.snagit], retired=True)  # retired: not counted
        group = self.group("Snagit 2018")
        self.assertEqual((group.seats, len(group.installed), group.over), (2, 3, 1))
        self.lic([self.snagit], seats=None)
        self.assertEqual(self.group("Snagit 2018").over, 0)  # an unlimited key

    def test_windows_counts_the_os_too(self):
        self.lic([self.win], seats=1)
        self.pc("SW-SCAN", [self.win])  # Spiceworks listed Windows as software
        self.pc("AGENT-PC", os_name="Microsoft Windows 11 Pro")  # our agent: the OS
        self.pc("OTHER", os_name="Microsoft Windows 10 Pro")
        group = self.group("Windows 11 Pro")
        self.assertEqual([d.hostname for d in group.installed], ["AGENT-PC", "SW-SCAN"])
        self.assertEqual(group.over, 1)

    def test_an_upgrade_key_counts_for_each_title(self):
        win10 = Software.objects.create(name="Windows 10 Pro", vendor="Microsoft")
        self.lic([win10, self.win], seats=1)
        self.pc("A", os_name="Microsoft Windows 10 Pro")
        self.pc("B", os_name="Microsoft Windows 11 Pro")
        self.assertEqual([g.title for g in licenses.groups()], ["Windows 10 Pro", "Windows 11 Pro"])
        self.assertEqual((self.group("Windows 10 Pro").over, self.group("Windows 11 Pro").over), (0, 0))

    def test_keys_on_record_count_before_free_seats(self):
        volume = self.lic([self.snagit], seats=2)
        pcs = [self.pc(f"PC-{n}", [self.snagit]) for n in range(4)]
        volume.devices.set(pcs[:3])  # 3 PCs on a 2-seat key: recorded, so not "over"
        self.assertEqual((self.group("Snagit 2018").without_key, self.group("Snagit 2018").over), (1, 1))
        self.lic([self.snagit], seats=1)  # a free seat covers the last one
        self.assertEqual(self.group("Snagit 2018").over, 0)

    def test_live_or_old_scan(self):
        from django.utils import timezone

        from agents.models import Agent
        self.lic([self.snagit])
        fresh, old = self.pc("FRESH", [self.snagit]), self.pc("OLD-SCAN", [self.snagit])
        Agent.objects.create(kind=Agent.Kind.NATIVE, uid="u1", hostname="FRESH", device=fresh,
                             status=Agent.Status.APPROVED, last_contact_at=timezone.now())
        group = self.group("Snagit 2018")
        self.assertEqual(group.live_count, 1)
        self.assertEqual({d.hostname: d.live for d in group.installed}, {"FRESH": True, "OLD-SCAN": False})
        self.assertContains(self.client.get(reverse("licenses")), "OLD-SCAN*")

    def test_needs_review(self):
        good = self.lic([self.snagit], key="ABCDE-12345-KLMNO-PQRST-7RQ4P")
        dupe1 = self.lic([self.snagit], key="QQQQQ-11111-QQQQQ-QQQQQ-QQQQQ")
        dupe2 = self.lic([self.snagit], key="qqqqq11111qqqqqqqqqqqqqqq")
        words = self.lic([self.snagit], key="TECHSMITH SOFTWARE")
        untitled = self.lic([], key="ZZZZZ-22222-ZZZZZ-ZZZZZ-ZZZZZ")
        gone = self.lic([self.snagit], key="YYYYY-33333-YYYYY-YYYYY-YYYYY")
        gone.devices.set([self.pc("OLD", retired=True)])
        self.lic([self.snagit], key="TECHSMITH SOFTWARE", retired=True)  # retired: never flagged
        flagged = {lic.pk: lic.review for g in licenses.groups("review") for lic in g.licenses}
        self.assertEqual(flagged, {dupe1.pk: ["same key as another license"], dupe2.pk: ["same key as another license"],
                                   words.pk: ["doesn't look like a key"], untitled.pk: ["no software title"],
                                   gone.pk: ["only on retired PCs"]})
        self.assertNotIn(good.pk, flagged)
        self.assertContains(self.client.get(reverse("licenses") + "?show=review"), "only on retired PCs")

    def test_retired_keys_kept_not_counted(self):
        self.lic([self.snagit], seats=5, retired=True)
        self.assertEqual(licenses.groups("active"), [])
        self.assertEqual(self.group("Snagit 2018", "retired").seats, 0)

    def test_page_hides_keys_and_showing_is_logged(self):
        lic = self.lic([self.snagit])
        page = self.client.get(reverse("licenses"))
        self.assertContains(page, "Snagit 2018")
        self.assertNotContains(page, KEY)
        self.assertContains(page, "•••••-•••••-•••••-•••••-7RQ4P")
        shown = self.client.post(reverse("license_key", args=[lic.pk]))
        self.assertContains(shown, KEY)
        self.assertEqual(LicenseKeyAccess.objects.get().user, self.tech)

    def test_new_license_by_titles_and_pc(self):
        pc = self.pc("PC-7")
        self.pc("PC-8")
        response = self.client.post(reverse("license_new"), {
            "titles": "snagit 2018\nBrand New App", "key": KEY, "seat_limit": "1", "on_pcs": "pc-7\nPC-8", "name": "Front desk"})
        lic = SoftwareLicense.objects.get()
        self.assertRedirects(response, f"/inventory/licenses/?open={lic.pk}#license-{lic.pk}", fetch_redirect_response=False)
        self.assertEqual(sorted(s.name for s in lic.software.all()), ["Brand New App", "Snagit 2018"])  # reused + new
        self.assertEqual(Software.objects.filter(name__iexact="snagit 2018").count(), 1)
        self.assertEqual(sorted(d.hostname for d in lic.devices.all()), ["PC-7", "PC-8"])
        self.assertContains(self.client.get(reverse("device", args=[pc.pk])), "Front desk")

    def test_edit_never_shows_the_key_and_blank_keeps_it(self):
        lic = self.lic([self.snagit])
        page = self.client.get(reverse("license_edit", args=[lic.pk]))
        self.assertNotContains(page, KEY)
        self.client.post(reverse("license_edit", args=[lic.pk]), {"titles": "Snagit 2018", "key": "", "seat_limit": "3"})
        lic.refresh_from_db()
        self.assertEqual((lic.key, lic.seat_limit), (KEY, 3))

    def test_unknown_pc_is_an_error(self):
        response = self.client.post(reverse("license_new"), {"titles": "Snagit 2018", "key": KEY, "on_pcs": "NOPE"})
        self.assertContains(response, "No asset named or tagged")
        self.assertFalse(SoftwareLicense.objects.exists())

    def test_only_admins_delete(self):
        lic = self.lic([self.snagit])
        self.assertEqual(self.client.post(reverse("license_delete", args=[lic.pk])).status_code, 403)
        self.client.force_login(User.objects.create_user("boss", role=User.Role.ADMIN))
        self.client.post(reverse("license_delete", args=[lic.pk]))
        self.assertFalse(SoftwareLicense.objects.exists())

    def test_end_users_get_nothing(self):
        lic = self.lic([self.snagit])
        self.client.force_login(User.objects.create_user("avery", role=User.Role.USER) if hasattr(User.Role, "USER")
                                else User.objects.create_user("avery"))
        self.assertNotEqual(self.client.get(reverse("licenses")).status_code, 200)
        self.assertNotEqual(self.client.post(reverse("license_key", args=[lic.pk])).status_code, 200)
        self.assertFalse(LicenseKeyAccess.objects.exists())
