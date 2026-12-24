"""Finding the right AssetType for an agent's chassis or an imported type name."""

from .models import AssetType

CHASSIS = {"laptop": "Laptop", "tablet": "Tablet", "desktop": "Desktop", "server": "Server"}

# Spiceworks' type names, folded into ours (see migration 0010_asset_types).
LEGACY = {
    "computer": "Desktop", "nuc": "Desktop", "minipc": "Desktop", "nas": "Server",
    "lcd": "Monitor", "port replicator": "Dock", "docking station": "Dock",
    "laptop accessories": "Accessory", "auto air ac adapter": "Accessory", "laptop stand": "Accessory",
    "wireless keyboard/mouse": "Accessory",
    "hard drive": "Storage", "external hard drive": "Storage", "external hard drive case": "Storage",
    "hard drive bay": "Storage", "offsite backup drive": "Storage",
    "copier": "Printer", "print server (card)": "Printer", "networkprinter": "Printer",
    "scanner network": "Scanner", "scanner usb": "Scanner", "network scanner": "Scanner",
    "switch": "Network device", "hub": "Network device", "networking - access point": "Network device",
    "broadband modem": "Network device", "mobile broadband": "Network device",
    "cellular equipment": "Network device", "snmpdevice": "Network device", "httpdevice": "Network device",
    "network interface card": "Component", "ram": "Component",
    "voip device": "Phone", "voipdevice": "Phone", "phone system device": "Phone",
    "battery backup": "UPS", "postage meter": "Other",
}


def computer_type(chassis, virtual=False):
    """The type for a computer an agent reports: its chassis, else Server for a VM, else Desktop.
    None if the admin has removed those types (the asset then stays unclassified)."""
    name = CHASSIS.get((chassis or "").lower()) or ("Server" if virtual else "Desktop")
    return (AssetType.objects.filter(name__iexact=name).first()
            or AssetType.objects.filter(category=AssetType.Category.COMPUTER).first())


def type_named(raw):
    """An imported type name as one of ours; a name we don't know becomes a new Accessory type."""
    raw = " ".join((raw or "").split())[:64]
    if not raw or raw.lower() == "unknown":
        return None
    name = LEGACY.get(raw.lower(), raw)
    found = AssetType.objects.filter(name__iexact=name).first()
    return found or AssetType.objects.create(name=name, order=900)
