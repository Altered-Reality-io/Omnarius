import os
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from config import version

A = "a" * 40
B = "b" * 40


def fake_git(head="ref: refs/heads/master\n", loose=None, packed=None, origin=None):
    d = Path(tempfile.mkdtemp())
    (d / "HEAD").write_text(head)
    if loose:
        (d / "refs/heads").mkdir(parents=True)
        (d / "refs/heads/master").write_text(loose + "\n")
    if origin:
        (d / "refs/remotes/origin").mkdir(parents=True)
        (d / "refs/remotes/origin/master").write_text(origin + "\n")
    if packed:
        (d / "packed-refs").write_text(f"# pack-refs with: peeled\n{packed} refs/heads/master\n")
    return d


class GitHeadTests(TestCase):
    def test_loose_packed_detached_and_missing(self):
        self.assertEqual(version.git_head(fake_git(loose=A)), A)
        self.assertEqual(version.git_head(fake_git(packed=B)), B)
        self.assertEqual(version.git_head(fake_git(head=A + "\n")), A)
        self.assertEqual(version.git_head("/nonexistent"), "")

    def test_build_version_file(self):
        out = Path(tempfile.mkdtemp()) / "VERSION"
        with mock.patch.object(version, "VERSION_FILE", out), mock.patch.object(version, "BASE", Path("/nowhere")):
            version.write_build_version()
            self.assertEqual(version.running()[0], "unknown")


class StatusTests(TestCase):
    def setUp(self):
        version._cache["value"] = None
        self.tech = User.objects.create_user("jordan", role=User.Role.TECH)
        self.client.force_login(self.tech)

    def page(self, running, repo):
        version._cache["value"] = None
        with mock.patch.object(version, "running", return_value=(running, "2026-11-11 18:00Z")), \
                mock.patch.object(version, "REPO", "https://git.example.com/omnarius"), \
                mock.patch.dict("os.environ", {"HELPDESK_REPO_GIT": str(repo)}):
            return self.client.get(reverse("queue"))

    def test_shows_the_running_commit(self):
        r = self.page(A, fake_git(loose=A))
        self.assertContains(r, A[:7])
        self.assertContains(r, f"/commit/{A}")
        self.assertNotContains(r, "ver-banner")
        with mock.patch.object(version, "REPO", ""), mock.patch.object(version, "running", return_value=(A, "")):
            self.assertEqual(version.status()["url"], "")  # HELPDESK_REPO_URL set blank: no link

    def test_links_upstream_unless_told_otherwise(self):
        import importlib
        try:
            with mock.patch.dict("os.environ", {}, clear=False):
                os.environ.pop("HELPDESK_REPO_URL", None)
                self.assertEqual(importlib.reload(version).REPO, version.UPSTREAM)
            with mock.patch.dict("os.environ", {"HELPDESK_REPO_URL": "https://git.example.com/fork/"}):
                self.assertEqual(importlib.reload(version).REPO, "https://git.example.com/fork")
        finally:
            importlib.reload(version)

    def test_pulled_but_not_rebuilt(self):
        r = self.page(A, fake_git(loose=B))
        self.assertContains(r, "the checkout changed but the containers didn")

    def test_github_ahead_of_checkout(self):
        r = self.page(A, fake_git(loose=A, origin=B))
        self.assertContains(r, "GitHub has newer code")

    def test_no_checkout_mounted_no_banner(self):
        r = self.page(A, "/nonexistent")
        self.assertNotContains(r, "ver-banner")

    def test_unknown_build_never_warns(self):
        r = self.page("unknown", fake_git(loose=B))
        self.assertContains(r, "unknown")
        self.assertNotContains(r, "ver-banner")
