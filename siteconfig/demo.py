"""A made-up organisation for trying Omnarius out and for screenshots: people, assets with
their software, tickets with replies, licenses, agents and recurring tickets, spread over
the last few months. Every name, address and number here is invented: example.com
addresses, 555-01xx phone numbers, serials and license keys that start with DEMO.

Only ever loaded into an empty install: see the load_demo command."""

import random
import secrets
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

DOMAIN = "example.com"
ORG = "Juniper Ridge Clinic"

TECHS = [
    ("sam.ortiz", "Sam", "Ortiz", "IT Technician"),
    ("priya.nair", "Priya", "Nair", "Systems Administrator"),
]

PEOPLE = [
    ("Avery", "Brooks", "Front Desk", "Receptionist"),
    ("Jordan", "Kim", "Front Desk", "Patient Coordinator"),
    ("Morgan", "Hayes", "Billing", "Billing Manager"),
    ("Riley", "Chen", "Billing", "Billing Specialist"),
    ("Casey", "Patel", "Billing", "Insurance Specialist"),
    ("Taylor", "Reyes", "Clinical", "Nurse Practitioner"),
    ("Jamie", "Foster", "Clinical", "Registered Nurse"),
    ("Drew", "Coleman", "Clinical", "Medical Assistant"),
    ("Quinn", "Alvarez", "Clinical", "Physician"),
    ("Rowan", "Bennett", "Clinical", "Physician"),
    ("Skyler", "Ward", "Lab", "Lab Technician"),
    ("Emerson", "Price", "Lab", "Lab Supervisor"),
    ("Harper", "Diaz", "Administration", "Practice Manager"),
    ("Logan", "Murphy", "Administration", "HR Coordinator"),
    ("Parker", "Russell", "Administration", "Office Manager"),
    ("Reese", "Sullivan", "Marketing", "Marketing Coordinator"),
    ("Finley", "Gray", "Clinical", "Physical Therapist"),
    ("Hayden", "Torres", "Front Desk", "Scheduler"),
]

CATEGORIES = ["Hardware", "Software", "Accounts & access", "Network", "Printing", "Email", "Phones"]

SOFTWARE = [  # name, vendor, version, on every PC?
    ("Microsoft 365 Apps for enterprise - en-us", "Microsoft Corporation", "16.0.19127.20154", True),
    ("Microsoft Edge", "Microsoft Corporation", "142.0.3595.53", True),
    ("Google Chrome", "Google LLC", "143.0.7499.110", True),
    ("Microsoft Teams", "Microsoft Corporation", "25290.205.4069.4894", True),
    ("Adobe Acrobat (64-bit)", "Adobe", "25.001.20937", True),
    ("7-Zip 25.01 (x64)", "Igor Pavlov", "25.01", False),
    ("Zoom Workplace (64-bit)", "Zoom Communications, Inc.", "6.6.11", False),
    ("Adobe Acrobat Pro", "Adobe", "25.001.20937", False),
    ("Notepad++ (64-bit x64)", "Notepad++ Team", "8.8.8", False),
    ("VLC media player", "VideoLAN", "3.0.21", False),
    ("Microsoft Visio - en-us", "Microsoft Corporation", "16.0.19127.20154", False),
    ("Citrix Workspace 2503", "Citrix Systems, Inc.", "25.3.10.69", False),
    ("Dragon Medical One", "Nuance Communications", "2025.3", False),
    ("Python 3.13.9 (64-bit)", "Python Software Foundation", "3.13.9150.0", False),
]

# (summary, category, description, [(who, public, text), ...]) where who is "user" or "tech"
STORIES = [
    ("Laptop won't connect to Wi-Fi after the update", "Network",
     "Since this morning my laptop says 'No internet, secured' on the office Wi-Fi. My phone works fine.",
     [("tech", True, "Thanks, I'll take a look. Can you try forgetting the network and joining it again?"),
      ("user", True, "Tried that, same thing."),
      ("tech", False, "Wireless driver went back to an old version after the feature update. Reinstalled the "
                      "vendor driver."),
      ("tech", True, "Should be fixed now: the update had swapped the Wi-Fi driver. Let me know if it drops again.")]),
    ("Printer in billing is printing blank pages", "Printing",
     "The billing printer feeds paper but nothing is on it.",
     [("tech", True, "On my way over."),
      ("tech", False, "Toner cartridge seal tab was never pulled. New cartridge installed last week by a temp."),
      ("tech", True, "All set: the new toner still had its seal on. Printing fine now.")]),
    ("New hire starting Monday: Marketing", "Accounts & access",
     "We have a new marketing coordinator starting Monday. They need an account, email and a laptop.",
     [("tech", True, "Got it. Laptop is imaged and on the shelf; the account goes live Sunday night."),
      ("tech", False, "Assigned the spare Latitude. Added to Marketing group and the shared calendar."),
      ("user", True, "Thank you!")]),
    ("Can't open attachments in Outlook", "Email",
     "Every PDF attachment says 'The file could not be previewed'.",
     [("tech", True, "Does it open if you save it first and double-click it?"),
      ("user", True, "Yes, that works."),
      ("tech", True, "The previewer was turned off by the last Acrobat update. I switched it back on: try now."),
      ("user", True, "Works, thanks.")]),
    ("Monitor flickering at front desk", "Hardware",
     "The left monitor at the front desk keeps going black for a second.",
     [("tech", True, "I'll swap the cable first, then the monitor if that doesn't do it."),
      ("tech", False, "Cable was fine. Swapped the monitor for a spare; old one goes back under warranty."),
      ("tech", True, "Swapped the monitor. Let me know if the new one gives you any trouble.")]),
    ("Password expired and locked out", "Accounts & access",
     "I'm locked out of my computer, it says my password expired.",
     [("tech", True, "Unlocked. You'll be asked for a new password at sign-in."),
      ("user", True, "I'm back in, thanks.")]),
    ("Dictation software not picking up the microphone", "Software",
     "Dragon stopped hearing my headset after I moved offices.",
     [("tech", True, "Which headset are you using now, the wired one or the wireless?"),
      ("user", True, "Wireless."),
      ("tech", False, "Windows default input was the laptop mic. Set the headset as default and re-ran the "
                      "audio check in Dragon."),
      ("tech", True, "Fixed: Windows was using the laptop's microphone. The headset is the default now.")]),
    ("Phone at nurse station has no dial tone", "Phones",
     "The desk phone at the nurse station has no dial tone.",
     [("tech", True, "Checking the switch port now."),
      ("tech", False, "Patch cable unplugged at the switch during the cleaning crew visit. Re-patched port 14."),
      ("tech", True, "Back up: it had come unplugged in the closet.")]),
    ("Request: second monitor for billing", "Hardware",
     "Can I get a second monitor? Switching between the billing system and spreadsheets is slow.",
     [("tech", True, "We have a spare 24\" in stock. I'll set it up this afternoon."),
      ("user", True, "Great, thank you.")]),
    ("Shared drive mapping missing", "Network",
     "My S: drive disappeared.",
     [("tech", True, "Can you restart and see if it comes back? It's mapped at sign-in."),
      ("user", True, "Still missing."),
      ("tech", False, "Group policy wasn't applying: the laptop had been off the network for 3 weeks. gpupdate "
                      "fixed it."),
      ("tech", True, "Fixed. It needed to catch up on settings after being away from the office.")]),
    ("Scanner sends to the wrong email", "Printing",
     "When I scan to email from the copier it goes to someone else's address.",
     [("tech", True, "The copier's address book had your name on an old entry. Corrected it."),
      ("user", True, "Perfect.")]),
    ("Slow computer in the lab", "Hardware",
     "The lab PC takes 10 minutes to start and freezes when I open the results portal.",
     [("tech", True, "That one is due for replacement. Let me check the disk in the meantime."),
      ("tech", False, "Disk at 98% full with old temp exports. Cleaned up 60 GB. Replacement is on the budget "
                      "list for next quarter."),
      ("tech", True, "Cleared up a lot of space, which should help. A new PC is planned for next quarter.")]),
    ("Teams camera not working", "Software",
     "Nobody can see me in Teams meetings.",
     [("tech", True, "The camera privacy shutter on that model is a small slider above the screen: is it closed?"),
      ("user", True, "Oh. Yes. It works now, sorry!")]),
    ("VPN keeps disconnecting from home", "Network",
     "Working from home, the VPN drops every 20 minutes or so.",
     [("tech", True, "Is that on your home Wi-Fi or wired?"),
      ("user", True, "Wi-Fi."),
      ("tech", True, "Updated the VPN client and turned off Wi-Fi power saving. Give it a day and tell me how "
                     "it goes.")]),
    ("Suspicious email asking for a gift card", "Email",
     "I got an email that looks like it's from Harper asking me to buy gift cards.",
     [("tech", True, "Good catch: that's a scam, not from Harper. I've blocked the sender. Please delete it."),
      ("tech", False, "Same message went to 6 people. Purged from all mailboxes.")]),
    ("Need access to the HR folder", "Accounts & access",
     "I need access to the HR folder on the shared drive for the new benefits forms.",
     [("tech", False, "Approved by Harper by email."),
      ("tech", True, "Done. Sign out and back in to see it.")]),
    ("Label printer offline", "Printing",
     "The specimen label printer in the lab shows offline.",
     [("tech", True, "Power cycled it and it picked its address back up. Working now.")]),
    ("Keyboard missing keys", "Hardware",
     "The E and R keys on my keyboard stopped working.",
     [("tech", True, "Dropping off a new keyboard in 10 minutes.")]),
    ("Can't sign in to the patient portal admin page", "Software",
     "The portal admin page says my account is disabled.",
     [("tech", True, "That's the vendor's account, not ours. I've opened a case with them and will update you."),
      ("tech", False, "Vendor case opened. They disabled accounts with no sign-in for 90 days.")]),
    ("Calendar invites going to the wrong time zone", "Email",
     "Meetings I send show up an hour off for everyone else.",
     [("tech", True, "Your laptop's time zone was set to the wrong one. Fixed it: try sending one to yourself.")]),
]


def _at(days_ago, hour=9, minute=0):
    day = timezone.localdate() - timedelta(days=days_ago)
    return timezone.make_aware(datetime.combine(day, time(hour, minute)))


def is_empty():
    """True when there's nothing a demo could mix with: no tickets, no assets."""
    from inventory.models import Device
    from tickets.models import Ticket
    return not Ticket.objects.exists() and not Device.objects.exists()


@transaction.atomic
def load(admin=None, seed=7):
    """Fill an empty install. Returns a summary dict."""
    from accounts.models import User
    from agents.models import Agent
    from inventory.models import (AssetType, Device, DeviceStatus, Disk, NetworkAdapter, Site, Software,
                                  SoftwareInstall, SoftwareLicense)
    from tickets.models import Category, Comment, RecurringTicket, Ticket, TimeEntry

    from . import conf

    rng = random.Random(seed)
    now = timezone.now()

    for name, value in (("ORG_NAME", ORG), ("MAIL_INTERNAL_DOMAIN", DOMAIN),
                        ("AGENT_ENROLLMENT_KEY", secrets.token_urlsafe(24))):
        if getattr(conf, name) in ("", "IT", None):
            try:
                conf.save(name, value, allow_once=True)
            except ValueError:
                pass  # set in the server's environment: that wins

    # ---- people
    techs = []
    for username, first, last, title in TECHS:
        techs.append(User.objects.create_user(
            username, email=f"{username}@{DOMAIN}", first_name=first, last_name=last,
            display_name=f"{first} {last}", title=title, department="IT", role=User.Role.TECH,
            password=secrets.token_urlsafe(24)))  # nobody signs in as them
    if admin:
        techs.append(admin)
    people = []
    for first, last, dept, title in PEOPLE:
        username = f"{first}.{last}".lower()
        people.append(User.objects.create_user(
            username, email=f"{username}@{DOMAIN}", first_name=first, last_name=last,
            display_name=f"{first} {last}", title=title, department=dept, location="Main office",
            office_phone=f"555-0{rng.randint(100, 199)}", role=User.Role.END_USER, password=None))

    # ---- places and kinds of things
    office = Site.objects.get_or_create(name="Office")[0]
    remote = Site.objects.get_or_create(name="Remote")[0]
    annex = Site.objects.get_or_create(name="Annex", defaults={"order": 5})[0]
    kind = {t.name: t for t in AssetType.objects.all()}
    status = {s.name: s for s in DeviceStatus.objects.all()}
    deployed, spare, repair = status.get("Deployed"), status.get("Ready to Deploy"), status.get("Out for Repair")

    software = {name: Software.objects.get_or_create(name=name, defaults={"vendor": vendor})[0]
                for name, vendor, _, _ in SOFTWARE}
    versions = {name: version for name, _, version, _ in SOFTWARE}
    always = [name for name, _, _, everywhere in SOFTWARE if everywhere]
    extras = [name for name, _, _, everywhere in SOFTWARE if not everywhere]

    models = [  # asset type, manufacturer, model, cpu, memory GB, price
        ("Laptop", "Dell Inc.", "Latitude 7450", "Intel(R) Core(TM) Ultra 7 165U", 16, 1489),
        ("Laptop", "Lenovo", "ThinkPad T14 Gen 5", "Intel(R) Core(TM) Ultra 5 135U", 16, 1329),
        ("Laptop", "HP", "EliteBook 840 G11", "Intel(R) Core(TM) Ultra 5 125U", 16, 1399),
        ("Desktop", "Dell Inc.", "OptiPlex 7020 Micro", "Intel(R) Core(TM) i5-14500T", 16, 949),
        ("Desktop", "HP", "Elite Mini 800 G9", "12th Gen Intel(R) Core(TM) i5-12500T", 8, 899),
    ]

    devices, serial = [], 1000

    def add(hostname, type_name, manufacturer="", model="", **fields):
        nonlocal serial
        serial += rng.randint(3, 40)
        d = Device.objects.create(hostname=hostname, asset_type=kind.get(type_name), manufacturer=manufacturer,
                                  model=model, serial_number=f"DEMO{serial}", status=fields.pop("status", deployed),
                                  **fields)
        devices.append(d)
        return d

    pcs = []
    owners = people + techs[:2]
    for i, person in enumerate(owners):
        type_name, make, model, cpu, memory, price = models[i % len(models)]
        bought = timezone.localdate() - timedelta(days=rng.randint(60, 1900))
        on_site = not (type_name == "Laptop" and i % 3 == 0)  # every third laptop works from home
        site = remote if not on_site else annex if person.department == "Lab" else office
        pc = add(f"{'L' if type_name == 'Laptop' else 'D'}-{person.last_name.upper()[:6]}{i + 1:02d}", type_name,
                 make, model, cpu=cpu, cpu_count=1, memory_mb=memory * 1024,
                 os_name="Microsoft Windows 11 Pro", os_version="10.0.26200", os_build=f"26200.{rng.choice([7171, 7462, 7623])}",
                 os_architecture="64-bit", domain="JRC", ip_address=f"10.20.{1 if on_site else 30}.{20 + i}",
                 mac_address=":".join(f"{rng.randint(0, 255):02X}" for _ in range(6)),
                 current_user=f"JRC\\{person.username}", primary_user=person,
                 site=site, purchase_date=bought, purchase_price=price,
                 warranty_expires=bought + timedelta(days=365 * 3), purchase_order=f"PO-{2400 + i * 7}",
                 last_boot_at=now - timedelta(hours=rng.randint(2, 200)),
                 last_seen_at=now - timedelta(minutes=rng.randint(3, 600)),
                 smbios_uuid=f"DE30DE30-0000-4000-8000-{i + 1:012d}")
        free = 12 if i == 4 else rng.randint(40, 380)  # one nearly full, for the health check
        Disk.objects.create(device=pc, name="C:", volume_name="Windows", file_system="NTFS",
                            size_bytes=512 * 10**9, free_bytes=free * 10**9,
                            bitlocker="Off" if i in (6, 17) else "On")  # and two to fix
        NetworkAdapter.objects.create(device=pc, name="Intel(R) Wi-Fi 7 BE200" if type_name == "Laptop"
                                      else "Intel(R) Ethernet Connection I219-LM",
                                      mac_address=pc.mac_address, ip_addresses=pc.ip_address,
                                      gateway="10.20.1.1", dns_servers="10.20.1.10", dhcp_enabled=True)
        if i == len(owners) - 1:  # brand new: no agent on it yet, so nothing reported
            Device.objects.filter(pk=pc.pk).update(last_seen_at=None, last_boot_at=None, current_user="")
            pc.refresh_from_db()
            pcs.append(pc)
            continue
        for name in always + rng.sample(extras, rng.randint(1, 4)):
            SoftwareInstall.objects.create(device=pc, software=software[name], version=versions[name],
                                           install_date=bought + timedelta(days=rng.randint(1, 50)))
        pcs.append(pc)

    # Two spares on the shelf, one away for repair, one long retired.
    for n in (1, 2):
        add(f"L-SPARE{n:02d}", "Laptop", "Dell Inc.", "Latitude 7450", status=spare, site=office,
            location="IT closet, shelf 2", purchase_date=timezone.localdate() - timedelta(days=40),
            warranty_expires=timezone.localdate() + timedelta(days=365 * 3 - 40))
    add("L-LOANER", "Laptop", "Lenovo", "ThinkPad T14 Gen 3", status=repair, site=office,
        notes="Hinge cracked; with the vendor for warranty repair.")
    add("D-OLDLAB01", "Desktop", "Dell Inc.", "OptiPlex 7050", site=office, retired=True,
              retired_at=timezone.localdate() - timedelta(days=200), retired_notes="eCycled with the 2025 batch")

    # Servers, network, printers, and what's plugged into the PCs.
    host = add("SRV-HOST01", "Server", "Dell Inc.", "PowerEdge R660xs", site=office, location="Server room",
               os_name="Microsoft Windows Server 2025 Datacenter", os_version="10.0.26100", memory_mb=262144,
               cpu="Intel(R) Xeon(R) Silver 4510", cpu_count=2, ip_address="10.20.1.5",
               warranty_expires=timezone.localdate() + timedelta(days=50),  # due soon: the warranty report
               purchase_date=timezone.localdate() - timedelta(days=365 * 5 - 50))
    for name, ip, role in (("SRV-DC01", "10.20.1.10", "Domain controller"), ("SRV-FILE01", "10.20.1.11", "File server")):
        add(name, "Server", "Microsoft Corporation", "Virtual Machine", is_virtual=True, site=office,
            os_name="Microsoft Windows Server 2025 Standard", os_version="10.0.26100", memory_mb=16384,
            ip_address=ip, notes=f"{role}. VM on {host.hostname}.")
    add("FW-01", "Network device", "Example Networks", "EN-400 firewall", site=office, location="Server room",
        ip_address="10.20.1.1")
    add("SW-CORE01", "Network device", "Example Networks", "EN-S48 switch", site=office, location="Server room",
        ip_address="10.20.1.2")
    add("AP-LOBBY", "Network device", "Example Networks", "EN-AP7 access point", site=office,
        location="Lobby ceiling", ip_address="10.20.1.40")
    add("UPS-SRV", "UPS", "APC", "Smart-UPS 1500", site=office, location="Server room",
        notes="Battery replaced 2025-10.")
    printers = [add(name, "Printer", "HP", model, site=office, location=where, ip_address=ip)
                for name, model, where, ip in (
                    ("PRN-BILLING", "LaserJet Pro 4001dn", "Billing", "10.20.1.60"),
                    ("PRN-FRONT", "Color LaserJet Pro 4201dw", "Front desk", "10.20.1.61"),
                    ("PRN-LAB-LABEL", "Zebra ZD421", "Lab", "10.20.1.62"))]
    for pc in pcs[:8]:
        add(f"MON-{pc.hostname[2:]}", "Monitor", "Dell Inc.", "P2425H", site=pc.site, attached_to=pc,
            primary_user=pc.primary_user)
    for pc in [p for p in pcs if p.asset_type and p.asset_type.name == "Laptop"][:4]:
        add(f"DOCK-{pc.hostname[2:]}", "Dock", "Dell Inc.", "WD22TB4", site=pc.site, attached_to=pc,
            primary_user=pc.primary_user)

    # ---- agents: most PCs report in; one new machine waits for approval
    servers = list(Device.objects.filter(asset_type__name="Server", retired=False))
    for i, pc in enumerate(pcs[:-1] + servers):
        pc.smbios_uuid = pc.smbios_uuid or f"DE30DE30-0000-4000-8000-{900 + i:012d}"
        pc.last_seen_at = pc.last_seen_at or now - timedelta(minutes=5 + i)
        pc.save(update_fields=["smbios_uuid", "last_seen_at"])
        Agent.objects.create(kind=Agent.Kind.NATIVE, status=Agent.Status.APPROVED, uid=pc.smbios_uuid,
                             hostname=pc.hostname, serial_number=pc.serial_number, smbios_uuid=pc.smbios_uuid,
                             manufacturer=pc.manufacturer, model=pc.model, agent_version="1.0.18", device=pc,
                             token_hash=secrets.token_hex(32), last_ip=pc.ip_address, approved_at=now,
                             approved_by=techs[1], last_contact_at=pc.last_seen_at, last_report_at=pc.last_seen_at)
    Agent.objects.create(kind=Agent.Kind.NATIVE, status=Agent.Status.PENDING, uid="DE30DE30-0000-4000-8000-999999999999",
                         hostname="DESKTOP-7Q2M4KD", serial_number="DEMO9999", manufacturer="Dell Inc.",
                         model="OptiPlex 7020 Micro", agent_version="1.0.18", token_hash=secrets.token_hex(32),
                         last_ip="10.20.1.88", last_contact_at=now - timedelta(minutes=20))

    # ---- licenses (keys are obviously fake)
    visio = SoftwareLicense.objects.create(name="Visio volume", is_volume=True, seat_limit=10,
                                           key="DEMO0-VISIO-VOLUM-EKEY0-00000",
                                           notes="Volume license agreement; renewal with the reseller.")
    visio.software.set([software["Microsoft Visio - en-us"]])
    visio.devices.set([pc for pc in pcs if pc.software.filter(software=software["Microsoft Visio - en-us"]).exists()])
    acrobat = SoftwareLicense.objects.create(name="Acrobat Pro seats", seat_limit=4,
                                             expires_on=timezone.localdate() + timedelta(days=24),
                                             key="DEMO1-ACROB-ATPRO-KEY00-00000", notes="Annual subscription.")
    acrobat.software.set([software["Adobe Acrobat Pro"]])
    acrobat.devices.set([pc for pc in pcs if pc.software.filter(software=software["Adobe Acrobat Pro"]).exists()][:4])

    # ---- tickets
    categories = {name: Category.objects.get_or_create(name=name)[0] for name in CATEGORIES}
    tickets = []
    for n in range(60):
        summary, category, description, thread = STORIES[n % len(STORIES)]
        days_ago = int(150 * (1 - n / 60) ** 1.3) + rng.randint(0, 2)  # more of them lately
        opened = _at(days_ago, rng.randint(8, 16), rng.choice([2, 14, 27, 41, 55]))
        requester = rng.choice(people)
        tech = rng.choice(techs)
        recent = n >= 46
        state = (Ticket.Status.OPEN if recent and n % 3 else Ticket.Status.WAITING if recent
                 else Ticket.Status.CLOSED)
        ticket = Ticket.objects.create(
            summary=summary, description=description, category=categories[category],
            priority=rng.choice([1, 2, 2, 2, 3]) if category != "Email" or "gift card" not in summary else 1,
            source=rng.choice([Ticket.Source.EMAIL, Ticket.Source.EMAIL, Ticket.Source.WEB, Ticket.Source.PORTAL]),
            requester=requester, assignee=None if recent and n % 4 == 0 else tech, created_by=requester,
            status=state)
        pc = next((p for p in pcs if p.primary_user_id == requester.pk), None)
        if pc and category in ("Hardware", "Software", "Network"):
            ticket.devices.add(pc)
        elif category == "Printing":
            ticket.devices.add(rng.choice(printers))
        steps = thread if state == Ticket.Status.CLOSED else thread[:max(1, len(thread) // 2)]
        when, first_response = opened, None
        for who, public, text in steps:
            when += timedelta(minutes=rng.randint(12, 300))
            author = requester if who == "user" else (ticket.assignee or tech)
            c = Comment.objects.create(ticket=ticket, author=author, body=text, is_public=public,
                                       kind=Comment.Kind.COMMENT if public else Comment.Kind.NOTE,
                                       email_status="Emailed to the requester" if public and who == "tech" else "")
            Comment.objects.filter(pk=c.pk).update(created_at=when)
            if who == "tech" and public and first_response is None:
                first_response = when
        if ticket.assignee:
            t = TimeEntry.objects.create(ticket=ticket, user=ticket.assignee, seconds=rng.choice([300, 600, 900, 1800]))
            TimeEntry.objects.filter(pk=t.pk).update(created_at=when)
        closed = when + timedelta(minutes=20) if state == Ticket.Status.CLOSED else None
        Ticket.objects.filter(pk=ticket.pk).update(created_at=opened, updated_at=closed or when,
                                                   first_response_at=first_response, closed_at=closed)
        tickets.append(ticket)

    # A project with sub-tickets.
    project = Ticket.objects.create(summary="Replace the lab PCs", category=categories["Hardware"],
                                    description="Three lab PCs are past five years. Order, image, swap, eCycle.",
                                    requester=people[11], assignee=techs[1], created_by=techs[1], priority=2,
                                    source=Ticket.Source.WEB)
    for i, step in enumerate(["Order three OptiPlex 7020s", "Image and label the new PCs", "Swap and eCycle the old ones"]):
        sub = Ticket.objects.create(summary=step, parent=project, category=categories["Hardware"], requester=people[11],
                                    assignee=techs[i % 2], created_by=techs[1], source=Ticket.Source.WEB,
                                    status=Ticket.Status.CLOSED if i == 0 else Ticket.Status.OPEN)
        Ticket.objects.filter(pk=sub.pk).update(created_at=_at(12 - i), closed_at=_at(9) if i == 0 else None)
    Ticket.objects.filter(pk=project.pk).update(created_at=_at(12))

    # ---- recurring tickets
    today = timezone.localdate()
    RecurringTicket.objects.create(summary="Check last night's backups", category=categories["Hardware"],
                                   assignee=techs[1], every=1, unit=RecurringTicket.Unit.WEEK,
                                   starts_on=today - timedelta(days=today.weekday()),
                                   next_on=today + timedelta(days=7 - today.weekday()), created_by=techs[1],
                                   description="Restore one file from the backup to prove it works.")
    RecurringTicket.objects.create(summary="Review who has admin rights", category=categories["Accounts & access"],
                                   assignee=techs[1], every=3, unit=RecurringTicket.Unit.MONTH,
                                   starts_on=date(today.year, 1, 15), next_on=_next_quarter(today, 15),
                                   created_by=techs[1])
    toner = RecurringTicket.objects.create(summary="Check toner and paper", category=categories["Printing"],
                                           assignee=techs[0], every=1, unit=RecurringTicket.Unit.MONTH,
                                           starts_on=date(today.year, today.month, 1), per_asset=True,
                                           next_on=_next_month(today), created_by=techs[0])
    toner.devices.set(printers[:2])

    vault_passphrase, vault_code = _vault(rng, admin or techs[0], pcs, now)

    return {"people": len(people), "techs": len(TECHS), "assets": len(devices), "tickets": Ticket.objects.count(),
            "licenses": 2, "agents": Agent.objects.count(), "vault_passphrase": vault_passphrase,
            "vault_code": vault_code}


def _vault(rng, user, pcs, now):
    """A BitLocker vault with a recovery key for every encrypted PC the agent reports, as the
    agent would have sent them. Makes the vault when there isn't one yet: returns its
    passphrase and recovery code, (None, None) when the install already had a vault."""
    from inventory import vault
    from inventory.models import RecoveryKey

    passphrase = code = None
    current = vault.current()
    if current is None:
        passphrase = secrets.token_urlsafe(18)
        current, code = vault.create(passphrase, user)
    for pc in pcs:
        if pc.last_seen_at is None or not pc.disks.filter(name="C:", bitlocker="On").exists():
            continue
        # A BitLocker recovery password: eight groups of six digits, each a multiple of 11.
        password = "-".join(f"{rng.randrange(65536) * 11:06d}" for _ in range(8))
        protector = "{%08X-%04X-%04X-%04X-%012X}" % (rng.getrandbits(32), rng.getrandbits(16), rng.getrandbits(16),
                                                     rng.getrandbits(16), rng.getrandbits(48))
        key = RecoveryKey.objects.create(device=pc, volume="C:", protector_id=protector,
                                         ciphertext=vault.encrypt(password, current), vault_key_id=current.key_id,
                                         last_seen_at=pc.last_seen_at)
        if pc.purchase_date:  # first reported when the PC was set up, not today
            set_up = timezone.make_aware(datetime.combine(pc.purchase_date + timedelta(days=3), time(10)))
            RecoveryKey.objects.filter(pk=key.pk).update(first_seen_at=min(set_up, now))
    return passphrase, code


def _next_month(today, day=1):
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return date(year, month, day)


def _next_quarter(today, day):
    month = ((today.month - 1) // 3 + 1) * 3 + 1
    year = today.year + (month > 12)
    return date(year, (month - 1) % 12 + 1, day)

