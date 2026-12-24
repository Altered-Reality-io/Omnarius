"""Three overlapping fields become two clear ones.

Spiceworks left a free-text Location ("Inventory", "Remote Home/Office", "2nd Floor -
Accounting", 130-odd spellings) and a custom Deployed location (SERVER ROOM, LOCAL - HOME,
NOT DEPLOYED...). Now: a Site from a short list (Office, Remote...), the old text kept as
"where exactly", and the stage of life in Status. Deployed location wins when they disagree.

Statuses: Lost and Stolen added; the "Retired" status goes (the Retired checkbox is the
archive). Status is only filled where it was blank, for assets not retired.
The rules are a frozen copy of inventory/places.py.
"""

import re
from datetime import timedelta

from django.db import migrations
from django.utils import timezone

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


SITES = [("Office", 10), ("Remote", 20)]
NEW_STATUSES = [("Lost", "Can't be found", "red", 60), ("Stolen", "Reported stolen", "red", 65)]
DEFAULT_STATUSES = {"Ready to Deploy": ("Configured and ready to hand out", "sky", 30),
                    "Deployed": ("In use by its user or in its place", "green", 40)}


def forwards(apps, schema_editor):
    Device = apps.get_model("inventory", "Device")
    Site = apps.get_model("inventory", "Site")
    Status = apps.get_model("inventory", "DeviceStatus")
    sites = {name: Site.objects.get_or_create(name=name, defaults={"order": order})[0] for name, order in SITES}
    for name, description, color, order in NEW_STATUSES:
        Status.objects.get_or_create(name=name, defaults={"description": description, "color": color, "order": order})
    old_retired = Status.objects.filter(name__iexact="Retired").first()
    if old_retired:
        Device.objects.filter(status=old_retired).update(status=None)
        old_retired.delete()

    def status(name):
        found = Status.objects.filter(name__iexact=name).first()
        if not found:
            description, color, order = DEFAULT_STATUSES[name]
            found = Status.objects.create(name=name, description=description, color=color, order=order)
        return found

    recent = timezone.now() - timedelta(days=30)
    for d in Device.objects.all().iterator():
        site, detail, stage = read(d.location, d.deployed_location, has_person=bool(d.primary_user_id),
                                   reporting=bool(d.last_seen_at and d.last_seen_at >= recent))
        changes = {"location": detail[:255]}
        if site:
            if site not in sites:
                sites[site] = Site.objects.get_or_create(name=site, defaults={"order": 30})[0]
            changes["site"] = sites[site]
        if stage and not d.retired and d.status_id is None:
            changes["status"] = status(stage)
        Device.objects.filter(pk=d.pk).update(**changes)


class Migration(migrations.Migration):
    dependencies = [("inventory", "0013_sites")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
