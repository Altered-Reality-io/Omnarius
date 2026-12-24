"""
Turn the agent-reported Device.facts into the Health panel: a short list of
checks (ok / warn / bad / unknown) and one row per physical drive.
Thresholds live here so they are easy to argue with.
"""

import re
from datetime import date, timedelta

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

WEAR_WARN, WEAR_BAD = 50, 80          # % of rated SSD life used
PATCH_WARN, PATCH_BAD = 45, 90        # days since the newest hotfix
BATTERY_WARN, BATTERY_BAD = 60, 40    # % of design capacity left
TEMP_WARN, TEMP_BAD = 60, 70          # drive temperature, C


def check(label, value, state, detail=""):
    return {"label": label, "value": value, "state": state, "detail": detail}


# Facts come from agents and aren't trusted to have the right types: these read them as
# what the page needs, or nothing.
def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _str(value):
    return value if isinstance(value, str) else "" if value is None else str(value)


def _list(value):
    return value if isinstance(value, list) else []


def _facts(device):
    return device.facts if isinstance(device.facts, dict) else {}


def security_checks(device):
    f = _facts(device)
    checks = []

    tpm = f.get("tpm")
    if isinstance(tpm, dict):
        if not tpm.get("present"):
            checks.append(check("TPM", "None", "bad"))
        else:
            version = _str(tpm.get("version")) or "?"
            ok = version.startswith("2") and tpm.get("enabled") is not False
            checks.append(check("TPM", version, "ok" if ok else "warn", _str(tpm.get("manufacturer"))))

    if "secure_boot" in f or "firmware" in f:
        sb = f.get("secure_boot")
        firmware = _str(f.get("firmware"))
        state = "ok" if sb else ("bad" if firmware == "BIOS" else "warn" if sb is False else "unknown")
        value = "On" if sb else "Off" if sb is False else "Unknown"
        checks.append(check("Secure Boot", value, state, firmware))

    certs = f.get("secure_boot_certs")
    if isinstance(certs, dict):
        checks.append(secure_boot_cert_check(certs))

    # C: on Windows, / on Linux (where the agent reports LUKS in the same column).
    system_disk = next((d for d in device.disks.all() if d.name.upper() in ("C:", "/")), None)
    if system_disk and system_disk.bitlocker:
        state = "ok" if system_disk.bitlocker.startswith("On") else "bad" if system_disk.bitlocker == "Off" else "warn"
        label = "BitLocker C:" if system_disk.name.upper() == "C:" else "Disk encryption /"
        checks.append(check(label, system_disk.bitlocker, state))

    av = [a for a in _list(f.get("antivirus")) if isinstance(a, dict)]
    defender = f.get("defender") if isinstance(f.get("defender"), dict) else None
    active = [a for a in av if a.get("enabled") is not False and str(a.get("enabled", "true")).lower() != "false"]
    if active:
        names = ", ".join(_str(a.get("name")) or "?" for a in active)
        stale = [a for a in active if str(a.get("up_to_date", "true")).lower() == "false"]
        checks.append(check("Antivirus", names, "warn" if stale else "ok", "definitions out of date" if stale else ""))
    elif defender:
        on = defender.get("antivirus_enabled") and defender.get("realtime")
        checks.append(check("Antivirus", "Defender " + _str(defender.get("mode")), "ok" if on else "bad",
                            "" if on else "real-time protection off"))
    elif "antivirus" in f:
        checks.append(check("Antivirus", "None found", "bad"))

    last_patch = parse_date(str(f.get("last_patch_installed") or ""))
    if last_patch:
        age = (date.today() - last_patch).days
        state = "ok" if age < PATCH_WARN else "warn" if age < PATCH_BAD else "bad"
        checks.append(check("Last patch", last_patch.strftime("%b %-d, %Y"), state, "today" if age == 0 else f"{age} day{'s' if age != 1 else ''} ago"))

    if "pending_reboot" in f:
        pending = bool(f.get("pending_reboot"))
        reasons = ", ".join(_str(r) for r in _list(f.get("pending_reboot_reasons")))
        checks.append(check("Reboot", "Pending" if pending else "Not needed", "warn" if pending else "ok", reasons))

    battery = f.get("battery")
    if isinstance(battery, dict) and _num(battery.get("health_percent")) is not None:
        pct = battery["health_percent"]
        state = "ok" if pct >= BATTERY_WARN else "warn" if pct >= BATTERY_BAD else "bad"
        checks.append(check("Battery", f"{pct}%", state, "of design capacity"))

    return checks


# The 2011 Microsoft CAs expire during 2026 (KEK CA and UEFI CA in June,
# Windows Production PCA in October); PCs need the 2023 replacements in KEK and db.
def _subjects(certs, key):
    return [_str(c.get("subject")) for c in _list(certs.get(key)) if isinstance(c, dict)]


def secure_boot_cert_check(certs):
    kek, db = _subjects(certs, "kek"), _subjects(certs, "db")
    if not kek and not db:
        return check("Secure Boot certs", "Not readable", "unknown")
    missing = []
    if not any("KEK" in s and "2023" in s for s in kek):
        missing.append("KEK 2023")
    if not any("Windows UEFI CA 2023" in s for s in db):
        missing.append("Windows UEFI CA 2023")
    if missing:
        return check("Secure Boot certs", "2011 only" if all("2023" not in s for s in kek + db) else "Partly updated",
                     "warn", "missing " + ", ".join(missing))
    return check("Secure Boot certs", "2023 CAs", "ok", f"{len(db)} in db, {len(kek)} in KEK")


def secure_boot_cert_rows(device):
    certs = _facts(device).get("secure_boot_certs")
    if not isinstance(certs, dict):
        return []
    rows = []
    for store in ("kek", "db"):
        for c in _list(certs.get(store)):
            if isinstance(c, dict) and c.get("subject"):
                try:
                    expires = parse_date(_str(c.get("not_after")))
                except ValueError:
                    expires = None
                rows.append({"store": store.upper() if store == "kek" else "db", "subject": _str(c["subject"]),
                             "issuer": _str(c.get("issuer")), "expires": expires,
                             "expired": bool(expires and expires < date.today())})
    return rows


def _hours(hours):
    if _num(hours) is None:
        return ""
    days = hours / 24
    return f"{hours:,} h ({days / 365:.1f} yr)" if days >= 365 else f"{hours:,} h ({days:.0f} d)"


DRIVE_TEXT = ("model", "media", "bus", "serial", "health")
DRIVE_FLAGS = ("predict_failure", "critical_warning")


def _drive(d):
    """A drive's facts with each value the type the page uses: text as text, flags as
    bool or number, everything else a number; anything else is left out."""
    out = {}
    for key, value in d.items():
        if key in DRIVE_TEXT:
            out[key] = _str(value) if value is not None else None
        elif key in DRIVE_FLAGS:
            out[key] = value if isinstance(value, bool) or _num(value) is not None else None
        else:
            out[key] = _num(value)
    return out


def drive_rows(device):
    f = _facts(device)
    rows = []
    for d in _list(f.get("drives")):
        if not isinstance(d, dict):
            continue
        d = _drive(d)
        problems, state = [], "ok"

        def flag(level, text):
            nonlocal state
            problems.append(text)
            if level == "bad" or state == "ok":
                state = level

        if d.get("health") == "Unhealthy":
            flag("bad", "Windows reports unhealthy")
        elif d.get("health") == "Warning":
            flag("warn", "Windows reports a warning")
        if d.get("predict_failure"):
            flag("bad", "SMART predicts failure")
        wear = d.get("wear_percent")
        if wear is not None and wear >= WEAR_BAD:
            flag("bad", f"{wear}% worn")
        elif wear is not None and wear >= WEAR_WARN:
            flag("warn", f"{wear}% worn")
        uncorrected = (d.get("read_errors_uncorrected") or 0) + (d.get("write_errors_uncorrected") or 0)
        if uncorrected:
            flag("bad", f"{uncorrected} uncorrected errors")
        # From the drive's own SMART / NVMe health log.
        if d.get("critical_warning"):
            flag("bad", "drive critical warning")
        spare, threshold = d.get("available_spare_percent"), d.get("available_spare_threshold")
        if spare is not None and threshold and spare <= threshold:
            flag("bad", f"spare {spare}% (limit {threshold}%)")
        if d.get("media_errors"):
            flag("bad", f"{d['media_errors']} media errors")
        bad_sectors = (d.get("pending_sectors") or 0) + (d.get("uncorrectable_sectors") or 0)
        if bad_sectors:
            flag("bad", f"{bad_sectors} bad sectors")
        if d.get("reallocated_sectors"):
            flag("warn", f"{d['reallocated_sectors']} reallocated sectors")
        temp = d.get("temperature_c")
        if temp and temp >= TEMP_BAD:
            flag("bad", f"{temp} °C")
        elif temp and temp >= TEMP_WARN:
            flag("warn", f"{temp} °C")
        if not d.get("health") and d.get("predict_failure") is None and wear is None and d.get("power_on_hours") is None:
            state = "unknown"

        rows.append({
            "model": d.get("model") or "Drive",
            "kind": " · ".join(x for x in (d.get("media"), d.get("bus")) if x),
            "serial": d.get("serial") or "",
            "size": d.get("size_bytes"),
            "wear": wear,
            "hours": _hours(d.get("power_on_hours")),
            "hours_raw": d.get("power_on_hours"),
            "cycles": d.get("power_cycles"),
            "temp": temp,
            # 255 is a "no reading" placeholder (seen from a Samsung 990 PRO).
            "temp_max": d.get("temperature_max_c") if (d.get("temperature_max_c") or 0) < 150 else None,
            "written": d.get("data_written_bytes"),
            "unsafe_shutdowns": d.get("unsafe_shutdowns"),
            "state": state,
            "problems": problems,
        })
    return rows


# --- Updates and restarts (agent 1.0.16+) ---------------------------------

TIMELINE_SHOWN = 15                   # rows before "show more"

# kind -> (label, state); state picks the pill colour and marks rows that need a look.
POWER_KINDS = {
    "start": ("Started", "info"),
    "shutdown": ("Shut down", "info"),
    "restart": ("Restart requested", "info"),
    "unexpected": ("Unexpected shutdown", "bad"),
    "crash": ("Blue screen", "bad"),
    "sleep": ("Sleep", "quiet"),
    "wake": ("Woke", "quiet"),
}
UPDATE_RESULTS = {
    "succeeded": ("Update installed", "ok"),
    "succeeded with errors": ("Installed with errors", "warn"),
    "failed": ("Update failed", "bad"),
    "aborted": ("Update aborted", "warn"),
    "in progress": ("Update in progress", "info"),
    "not started": ("Update not started", "info"),
}
# Microsoft Store updates appear in Windows Update history as "<12-char Store id>-<package name>".
STORE_TITLE = re.compile(r"^[0-9A-Z]{12}-([A-Za-z0-9][\w.\-]+)$")
# Package name (or prefix ending in ".") -> what people call it. Anything else shows the package name.
STORE_APPS = {
    "MSTeams": "Microsoft Teams",
    "Microsoft.OutlookForWindows": "Outlook (new)",
    "Microsoft.MicrosoftOfficeHub": "Microsoft 365 (Office) app",
    "Microsoft.Office.OneNote": "OneNote",
    "Microsoft.Office.ActionsServer": "Office actions server",
    "Microsoft.Todos": "Microsoft To Do",
    "Microsoft.Whiteboard": "Whiteboard",
    "Microsoft.MicrosoftEdge.Stable": "Microsoft Edge",
    "Microsoft.OneDriveSync": "OneDrive",
    "Microsoft.CompanyPortal": "Company Portal",
    "Microsoft.Copilot": "Copilot",
    "Microsoft.WindowsAppRuntime.": "Windows App Runtime (framework for modern apps)",
    "Microsoft.WinAppRuntime.": "Windows App Runtime (framework for modern apps)",
    "Microsoft.VCLibs.": "Visual C++ runtime for Store apps",
    "Microsoft.UI.Xaml.": "UI framework for Store apps",
    "Microsoft.NET.Native.": ".NET Native runtime for Store apps",
    "Microsoft.WidgetsPlatformRuntime": "Widgets runtime",
    "MicrosoftWindows.Client.WebExperience": "Widgets",
    "Microsoft.WindowsStore": "Microsoft Store",
    "Microsoft.StorePurchaseApp": "Microsoft Store purchases",
    "Microsoft.DesktopAppInstaller": "App Installer (winget)",
    "Microsoft.SecHealthUI": "Windows Security",
    "MicrosoftCorporationII.QuickAssist": "Quick Assist",
    "Microsoft.WindowsTerminal": "Terminal",
    "Microsoft.WindowsNotepad": "Notepad",
    "Microsoft.Paint": "Paint",
    "Microsoft.ScreenSketch": "Snipping Tool",
    "Microsoft.Windows.Photos": "Photos",
    "Microsoft.WindowsCalculator": "Calculator",
    "Microsoft.WindowsCamera": "Camera",
    "Microsoft.WindowsAlarms": "Clock",
    "Microsoft.WindowsSoundRecorder": "Sound Recorder",
    "Microsoft.MicrosoftStickyNotes": "Sticky Notes",
    "Microsoft.ZuneMusic": "Media Player",
    "Microsoft.ZuneVideo": "Movies & TV",
    "Microsoft.YourPhone": "Phone Link",
    "Microsoft.GetHelp": "Get Help",
    "Microsoft.Getstarted": "Tips",
    "Microsoft.WindowsFeedbackHub": "Feedback Hub",
    "Microsoft.PowerAutomateDesktop": "Power Automate",
    "Microsoft.BingWeather": "Weather",
    "Microsoft.BingNews": "News",
    "Microsoft.BingSearch": "Bing search",
    "Microsoft.GamingApp": "Xbox",
    "Microsoft.XboxGamingOverlay": "Xbox Game Bar",
    "Microsoft.Xbox.TCUI": "Xbox UI",
    "Microsoft.XboxIdentityProvider": "Xbox sign-in",
    "Microsoft.MicrosoftSolitaireCollection": "Solitaire",
    "Microsoft.WindowsMaps": "Maps",
    "Microsoft.People": "People",
    "microsoft.windowscommunicationsapps": "Mail and Calendar (old)",
    "Microsoft.Windows.DevHome": "Dev Home",
    "Clipchamp.Clipchamp": "Clipchamp",
    "Microsoft.Windows.Ai.Copilot.Provider": "Copilot",
    "Microsoft.ApplicationCompatibilityEnhancements": "App compatibility fixes",
    "Microsoft.WebMediaExtensions": "Media codecs",
    "Microsoft.HEIFImageExtension": "Media codecs",
    "Microsoft.HEVCVideoExtension": "Media codecs",
    "Microsoft.VP9VideoExtensions": "Media codecs",
    "Microsoft.WebpImageExtension": "Media codecs",
    "Microsoft.AV1VideoExtension": "Media codecs",
    "Microsoft.MPEG2VideoExtension": "Media codecs",
    "Microsoft.RawImageExtension": "Media codecs",
}


def update_title(title):
    """(text to show, the raw title when it was rewritten)."""
    match = STORE_TITLE.match(title or "")
    if not match:
        return title or "", ""
    package = match.group(1)
    name = STORE_APPS.get(package) or next(
        (v for k, v in STORE_APPS.items() if k.endswith(".") and package.lower().startswith(k.lower())), None)
    return f"Store app: {name or package}", title


PILLS = {"ok": "good", "bad": "bad", "warn": "waiting", "info": "open", "quiet": "closed"}


TIMELINE_DAYS = 30
INCIDENT_GAP = timedelta(minutes=5)   # 41, 6008 and 1001 for one crash: one incident in the summary


def _count(value):
    try:
        return max(1, min(int(value), 10_000))
    except (TypeError, ValueError):
        return 1


def _when(value):
    """An aware datetime, or None. parse_datetime raises on well-formed but impossible
    values ("2026-02-30", "+99:99") and agents are not trusted to send good ones."""
    try:
        at = parse_datetime(str(value or ""))
    except (ValueError, OverflowError):
        return None
    return at if at and at.tzinfo else None


def _rows(facts, key):
    value = facts.get(key)
    return [r for r in value if isinstance(r, dict) and _when(r.get("at"))] if isinstance(value, list) else []


def _text(value):
    return "" if value is None else str(value)


def _failure_code(hresult):
    """Only HRESULTs with the failure bit; 0x00240005 (reboot required) is a success code."""
    try:
        return hresult if int(str(hresult), 16) & 0x80000000 else ""
    except ValueError:
        return ""


def timeline(device):
    """Windows Update history, power events and Office updates merged, newest first, last
    30 days. None when nothing reports them (Spiceworks, Linux, Windows agents before 1.0.16)."""
    f = _facts(device)
    if not any(k in f for k in ("update_history", "power_events", "software_updates")):
        return None
    cutoff = timezone.now() - timedelta(days=TIMELINE_DAYS)
    updates_in = [u for u in _rows(f, "update_history") if _when(u["at"]) >= cutoff]
    rows = []

    # The same title, operation and result again (Store apps log every package update):
    # one row, the newest, with a count. 1.0.17+ agents collapse these already.
    updates = {}
    for u in sorted(updates_in, key=lambda u: _when(u["at"]), reverse=True):
        key = (_text(u.get("title") or u.get("kb")), _text(u.get("operation")), _text(u.get("result")))
        if key in updates:
            updates[key]["count"] += _count(u.get("count"))
        else:
            updates[key] = {**u, "count": _count(u.get("count"))}

    # Windows reports "in progress" for an update installed and waiting for a restart. Say so
    # only when it fits: the PC has a restart pending, the entry is from this boot, and nothing
    # newer finished the same update.
    last_boot = device.last_boot_at
    finished = {}
    for (title, operation, result), u in updates.items():
        if result in ("succeeded", "failed", "succeeded with errors", "aborted"):
            at = _when(u["at"])
            finished[title, operation] = max(at, finished.get((title, operation), at))
    for (title, operation, result), u in updates.items():
        at = _when(u["at"])
        if (result == "in progress" and f.get("pending_reboot") is True
                and (last_boot is None or at > last_boot) and finished.get((title, operation), at) <= at):
            label, state = "Pending restart", "warn"
        else:
            label, state = UPDATE_RESULTS.get(result, ("Update", "info"))
        if operation == "uninstall":
            label = "Uninstalled" if state == "ok" else f"Uninstall {result or 'unknown'}"
        detail, raw = update_title(title)
        code = _failure_code(u.get("hresult"))
        if state in ("bad", "warn") and code:
            detail += f" (error {code})"
        if u["count"] > 1:
            detail += f" ×{u['count']}"
        rows.append({"at": at, "label": label, "state": state, "detail": detail, "raw": raw, "update": True})

    for u in _rows(f, "software_updates"):
        at = _when(u["at"])
        if at < cutoff:
            continue
        rows.append({"at": at, "label": "Office updated", "state": "ok", "update": True, "raw": "",
                     "detail": f"{_text(u.get('name'))}: {_text(u.get('from'))} → {_text(u.get('to'))} "
                               "(seen at this report; Office updates itself)"})

    for e in _rows(f, "power_events"):
        at, kind = _when(e["at"]), _text(e.get("kind"))
        if at < cutoff or kind not in POWER_KINDS:
            continue
        label, state = POWER_KINDS[kind]
        detail = _text(e.get("detail"))
        if kind == "restart":
            # 1074's detail starts with the type the PC logged, in the PC's language.
            lowered = detail.lower()
            if lowered.startswith(("power off", "shutdown")):
                label = "Shutdown requested"
            elif not lowered.startswith("restart"):
                label = "Restart or shutdown requested"
        rows.append({"at": at, "label": label, "state": state, "detail": detail, "update": False})

    rows.sort(key=lambda r: r["at"], reverse=True)
    for r in rows:
        r["pill"] = PILLS[r["state"]]

    failed = sum(1 for r in rows if r["update"] and r["state"] == "bad")
    # One crash logs several records (41, 6008, 1001); records minutes apart are one incident.
    incidents, last = 0, None
    for r in sorted((r for r in rows if not r["update"] and r["state"] == "bad"), key=lambda r: r["at"]):
        if last is None or r["at"] - last > INCIDENT_GAP:
            incidents += 1
        last = r["at"]
    summary = []
    if failed:
        summary.append(f"{failed} update{'s' if failed != 1 else ''} failed")
    if incidents:
        summary.append(f"{incidents} crash{'es' if incidents != 1 else ''} or unexpected shutdown{'s' if incidents != 1 else ''}")
    return {"rows": rows[:TIMELINE_SHOWN], "more": rows[TIMELINE_SHOWN:], "summary": " · ".join(summary)}
