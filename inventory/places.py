"""Reading Spiceworks-era location text: the Location column plus the custom
"Deployed location" field many shops added (SERVER ROOM, LOCAL - HOME, NOT DEPLOYED...)
become a site, a "where exactly" and a status. Used by the importer; migration 0014
holds a frozen copy of the same rules for data imported before it."""

import re

HOME_DEPLOYED = {"LOCAL - HOME", "NON-LOCAL - HOME"}
OFFICE_DEPLOYED = {"SERVER ROOM", "OFFICE"}
STOCK_DEPLOYED = {"NOT DEPLOYED", "INVENTORY"}
HOME = re.compile(r"\b(home|remote|house|parents|mobile)\b", re.I)
IN_BUILDING = re.compile(r"floor|basement", re.I)
STOCK = re.compile(r"^(inven[a-z]*|spare|server room - inventory)$", re.I)
BACKUP = re.compile(r"backup rotation", re.I)
UNKNOWN = re.compile(r"^\W*unknown\W*$", re.I)
# Location text that only names the site ("Remote / Home Ofiice", "Invenotry"): nothing
# left for "where exactly" once the site words and punctuation are gone.
SITE_WORDS = re.compile(r"[\W_]+|home|remote|of+i+ce|mobile|offsite|unknown|inven[a-z]*|spare", re.I)


def just_a_site(text):
    return not SITE_WORDS.sub("", text)


def read(location, deployed, *, has_person=False, reporting=False):
    """-> (site name or "", where exactly, status name or ""). Deployed location wins over
    the Location column when they disagree: it was the field kept up to date."""
    loc = " ".join((location or "").split())
    dep = (deployed or "").strip().upper()
    if dep in HOME_DEPLOYED or (dep and HOME.search(dep)):
        site = "Remote"
    elif dep in OFFICE_DEPLOYED or dep in STOCK_DEPLOYED:
        site = "Office"
    elif BACKUP.search(loc):
        site = "Offsite backup"
    elif HOME.search(loc) and not IN_BUILDING.search(loc):
        site = "Remote"
    elif loc and not UNKNOWN.match(loc):
        site = "Office"
    else:
        site = ""
    detail = "" if just_a_site(loc) or (site == "Offsite backup" and BACKUP.search(loc)) else loc
    if dep == "SERVER ROOM" and not detail:
        detail = "Server Room"
    if dep in STOCK_DEPLOYED or (STOCK.match(loc) and not dep and not has_person and not reporting):
        status = "Ready to Deploy"
    elif dep in HOME_DEPLOYED | OFFICE_DEPLOYED or (dep and HOME.search(dep)) or reporting or has_person:
        status = "Deployed"
    else:
        status = ""
    return site, detail, status
