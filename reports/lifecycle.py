"""
Windows support end dates, from Microsoft's lifecycle pages (checked
2026-10-30). Check the source before quoting one to an auditor.
"""

from datetime import date
import re

# Windows 11 feature updates: (version, Home/Pro end, Enterprise/Education end)
WIN11 = {
    22000: ("21H2", date(2023, 10, 10), date(2024, 10, 8)),
    22621: ("22H2", date(2024, 10, 8), date(2025, 10, 14)),
    22631: ("23H2", date(2025, 11, 11), date(2026, 11, 10)),
    26100: ("24H2", date(2026, 10, 13), date(2027, 10, 12)),
    26200: ("25H2", date(2027, 10, 12), date(2028, 10, 10)),
}
WIN10_END = date(2025, 10, 14)  # 22H2, the last release; older builds ended earlier
SERVERS = [  # (name fragment, extended support end) - most specific first
    ("2025", date(2034, 10, 10)),
    ("2022", date(2031, 10, 14)),
    ("2019", date(2029, 1, 9)),
    ("2016", date(2027, 1, 12)),
    ("2012", date(2023, 10, 10)),
    ("2008", date(2020, 1, 14)),
    ("2003", date(2015, 7, 14)),
]
OLD_CLIENTS = [("windows 8.1", date(2023, 1, 10)), ("windows 8", date(2016, 1, 12)),
               ("windows 7", date(2020, 1, 14)), ("windows xp", date(2014, 4, 8)), ("vista", date(2017, 4, 11))]


def build_number(device):
    """26200 from os_build '26200.9711', else from os_version '10.0.26200'."""
    match = re.match(r"(\d{4,5})\b", device.os_build or "")
    if match:
        return int(match.group(1))
    parts = re.findall(r"\d+", device.os_version or "")
    return int(parts[2]) if len(parts) >= 3 else None


def support(device):
    """(release label, end date or None, note)."""
    name = (device.os_name or "").lower()
    build = build_number(device)
    if "server" in name:
        for fragment, end in SERVERS:
            if fragment in name:
                return f"Server {fragment}", end, ""
        return "Server", None, "unknown version"
    for fragment, end in OLD_CLIENTS:
        if fragment in name:
            return fragment.title().replace("Xp", "XP"), end, ""
    if "windows 10" in name:
        return f"Windows 10 ({build})" if build else "Windows 10", WIN10_END, "ESU only after this date"
    if "windows 11" in name:
        if "ltsc" in name:
            return "Windows 11 LTSC", None, "LTSC: check lifecycle page"
        if build in WIN11:
            version, consumer, enterprise = WIN11[build]
            edu = any(w in name for w in ("enterprise", "education", " ent", "iot"))
            return f"Windows 11 {version}", enterprise if edu else consumer, "Enterprise/Education dates" if edu else ""
        return f"Windows 11 ({build or '?'})", None, "build not in table"
    return device.os_name or "Unknown", None, ""
