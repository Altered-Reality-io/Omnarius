"""Free-text device types become a managed list of asset types.

The ~40 Spiceworks-era spellings fold into about 15 types. A name not in the map
keeps its own type (category Accessory), so nothing is lost; blank stays blank
(Unclassified). "Computer" was the agent's placeholder: the chassis it reported
decides, then a VM is a Server and anything else a Desktop.

The lists are copied here, not imported, so this migration never changes meaning.
"""

from django.db import migrations, models
import django.db.models.deletion

C, N, A = "computer", "network", "accessory"

TYPES = [  # name, category, icon
    ("Desktop", C, "monitor"), ("Laptop", C, "laptop"), ("Server", C, "server"), ("Tablet", C, "laptop"),
    ("Printer", N, "printer"), ("Scanner", N, "printer"), ("Network device", N, "network"), ("Phone", N, "network"),
    ("Monitor", A, "monitor"), ("Dock", A, "box"), ("Storage", A, "hdd"), ("UPS", A, "box"),
    ("Accessory", A, "box"), ("Component", A, "box"), ("Other", A, "box"),
]

LEGACY = {
    "desktop": "Desktop", "nuc": "Desktop", "minipc": "Desktop",
    "laptop": "Laptop", "server": "Server", "nas": "Server", "tablet": "Tablet",
    "lcd": "Monitor", "monitor": "Monitor",
    "port replicator": "Dock", "dock": "Dock", "docking station": "Dock",
    "laptop accessories": "Accessory", "auto air ac adapter": "Accessory", "laptop stand": "Accessory",
    "wireless keyboard/mouse": "Accessory",
    "hard drive": "Storage", "external hard drive": "Storage", "external hard drive case": "Storage",
    "hard drive bay": "Storage", "offsite backup drive": "Storage",
    "printer": "Printer", "copier": "Printer", "print server (card)": "Printer",
    "scanner": "Scanner", "scanner network": "Scanner", "scanner usb": "Scanner", "network scanner": "Scanner",
    "network device": "Network device", "switch": "Network device", "hub": "Network device",
    "networking - access point": "Network device", "broadband modem": "Network device",
    "mobile broadband": "Network device", "cellular equipment": "Network device",
    "network interface card": "Component",
    "voip device": "Phone", "phone system device": "Phone",
    "battery backup": "UPS", "ram": "Component", "postage meter": "Other",
}

CHASSIS = {"laptop": "Laptop", "tablet": "Tablet", "desktop": "Desktop", "server": "Server"}


def forwards(apps, schema_editor):
    AssetType = apps.get_model("inventory", "AssetType")
    Device = apps.get_model("inventory", "Device")
    types = {}
    for order, (name, category, icon) in enumerate(TYPES):
        types[name] = AssetType.objects.create(name=name, category=category, icon=icon, order=order * 10)

    def named(name):
        if name not in types:
            types[name] = AssetType.objects.create(name=name[:64], category=A, icon="box", order=900)
        return types[name]

    for device in Device.objects.exclude(device_type="").only("device_type", "facts", "is_virtual"):
        raw = " ".join(device.device_type.split())
        if raw.lower() == "computer":
            chassis = (device.facts or {}).get("chassis", "")
            name = CHASSIS.get(chassis) or ("Server" if device.is_virtual else "Desktop")
        else:
            name = LEGACY.get(raw.lower(), raw)
        Device.objects.filter(pk=device.pk).update(asset_type=named(name))


def backwards(apps, schema_editor):
    Device = apps.get_model("inventory", "Device")
    for device in Device.objects.exclude(asset_type=None).select_related("asset_type"):
        Device.objects.filter(pk=device.pk).update(device_type=device.asset_type.name)


class Migration(migrations.Migration):
    dependencies = [("inventory", "0009_protect_recovery_keys")]

    operations = [
        migrations.CreateModel(
            name="AssetType",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=64, unique=True)),
                ("category", models.CharField(
                    choices=[("computer", "Computer"), ("network", "Network / printer"), ("accessory", "Accessory")],
                    default="accessory", max_length=16,
                    help_text="Computer: hardware, OS, software, health. Network / printer: IP and MAC address. "
                              "Accessory: neither; can be attached to a computer.")),
                ("icon", models.CharField(
                    choices=[("monitor", "Monitor / desktop"), ("laptop", "Laptop"), ("server", "Server"),
                             ("printer", "Printer"), ("network", "Network"), ("hdd", "Drive"), ("box", "Box")],
                    default="box", max_length=16)),
                ("order", models.PositiveSmallIntegerField(default=0)),
            ],
            options={"ordering": ["order", "name"]},
        ),
        migrations.AddField(
            model_name="device",
            name="asset_type",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name="devices", to="inventory.assettype", verbose_name="type"),
        ),
        migrations.RunPython(forwards, backwards),
        migrations.RemoveField(model_name="device", name="device_type"),
    ]
