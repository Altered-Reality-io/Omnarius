"""Which commit is running, and does it match the code checked out on the VM?

The image records its commit in /app/VERSION at build time (from the few .git files
.dockerignore lets in). compose mounts the VM's checkout's .git at /repo-git read-only, so
a `git pull` without `docker compose up -d --build` shows up as a mismatch. No git binary:
HEAD and refs are plain files.
"""
import os
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
VERSION_FILE = BASE / "VERSION"
# Where the commit in the sidebar links to. Unset: the upstream repository, the source of an
# unchanged install. A fork sets its own (HELPDESK_REPO_URL=https://github.com/you/omnarius);
# set but blank, the commit is shown without a link.
UPSTREAM = "https://github.com/Altered-Reality-io/Omnarius"
REPO = os.environ.get("HELPDESK_REPO_URL", UPSTREAM).rstrip("/")


def git_head(git_dir, ref=None):
    """The commit that HEAD (or `ref`, e.g. refs/remotes/origin/master) points at, or ""."""
    git_dir = Path(git_dir)
    try:
        if ref is None:
            head = (git_dir / "HEAD").read_text().strip()
            if not head.startswith("ref: "):
                return head  # detached
            ref = head[5:]
        loose = git_dir / ref
        if loose.is_file():
            return loose.read_text().strip()
        for line in (git_dir / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0]
    except OSError:
        pass
    return ""


def upstream_ref(git_dir):
    """origin's copy of the branch that's checked out (main, master, ...), or None when no
    branch is: a release tag is checked out, and there's nothing to be behind."""
    try:
        head = (Path(git_dir) / "HEAD").read_text().strip()
    except OSError:
        return None
    if not head.startswith("ref: refs/heads/"):
        return None
    return "refs/remotes/origin/" + head[len("ref: refs/heads/"):]


def write_build_version():
    """Docker build step: record the commit being built (or "unknown")."""
    sha = git_head(BASE / ".git") or "unknown"
    VERSION_FILE.write_text(f"{sha} {time.strftime('%Y-%m-%d %H:%M', time.gmtime())}Z\n")


def running():
    """(commit, built) of the code in this process."""
    try:
        sha, _, built = VERSION_FILE.read_text().strip().partition(" ")
        return sha, built
    except OSError:
        return git_head(BASE / ".git"), ""  # dev: running straight from the checkout


_cache = {"at": 0.0, "value": None}


def status():
    sha, built = running()
    now = time.monotonic()
    if _cache["value"] is None or now - _cache["at"] > 60:
        repo = Path(os.environ.get("HELPDESK_REPO_GIT", "/repo-git"))
        upstream = upstream_ref(repo)
        _cache["value"] = (git_head(repo), git_head(repo, upstream) if upstream else "")
        _cache["at"] = now
    checkout, origin = _cache["value"]
    known = sha and sha != "unknown"
    return {
        "sha": sha if known else "",
        "short": sha[:7] if known else "unknown",
        "built": built,
        "url": f"{REPO}/commit/{sha}" if known and REPO else "",
        "checkout": checkout[:7],
        "origin": origin[:7],
        # git pull ran but the containers weren't rebuilt (or the reverse: rebuilt, then reset).
        "stale": bool(known and checkout and checkout != sha),
        # The VM fetched newer commits from GitHub than it has checked out.
        "behind": bool(checkout and origin and origin != checkout),
    }
