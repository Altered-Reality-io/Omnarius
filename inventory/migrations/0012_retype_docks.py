from django.db import migrations

# Import cleanup, once: docks and a UPS that Spiceworks had under "Laptop Accessories".
RETYPE = {"UD-3900PDZ": "Dock", "PR02X": "Dock", "SU3000RTXL3U": "UPS"}


def retype(apps, schema_editor):
    AssetType = apps.get_model("inventory", "AssetType")
    Device = apps.get_model("inventory", "Device")
    for model, name in RETYPE.items():
        target = AssetType.objects.filter(name=name).first()
        if target:
            Device.objects.filter(model__iexact=model, asset_type__name="Accessory").update(asset_type=target)


class Migration(migrations.Migration):
    # On its own: Postgres won't alter a table with pending updates in the same transaction.
    dependencies = [("inventory", "0011_attached_and_history")]
    operations = [migrations.RunPython(retype, migrations.RunPython.noop)]
