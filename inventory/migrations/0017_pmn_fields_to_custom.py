"""Three Spiceworks-era columns become custom fields, with their values: "Connects to
office via" (text), "Windows 11 capable" (Yes / No / Maybe, computers only) and "Last
maintenance" (date). A field is only created where some asset has a value, so a new
install starts with none."""

from django.db import migrations

WIN11 = {"yes": "Yes", "no": "No", "maybe": "Maybe"}


def forwards(apps, schema_editor):
    Device = apps.get_model("inventory", "Device")
    CustomField = apps.get_model("inventory", "CustomField")
    AssetType = apps.get_model("inventory", "AssetType")

    def field(name, kind, order, choices="", computers_only=False):
        cf, _ = CustomField.objects.get_or_create(name=name, defaults={"kind": kind, "choices": choices, "order": order})
        if computers_only:
            cf.types.set(AssetType.objects.filter(category="computer"))
        return f"cf{cf.pk}"  # CustomField.key

    keys = {}
    if Device.objects.exclude(connection_type="").exists():
        keys["connection_type"] = field("Connects to office via", "text", 10)
    if Device.objects.exclude(win11_capable="").exists():
        keys["win11_capable"] = field("Windows 11 capable", "choice", 20, "Yes\nNo\nMaybe", computers_only=True)
    if Device.objects.exclude(last_maintenance_date=None).exists():
        keys["last_maintenance_date"] = field("Last maintenance", "date", 30)
    if not keys:
        return
    for d in Device.objects.only("custom", "connection_type", "win11_capable", "last_maintenance_date").iterator():
        custom = dict(d.custom or {})
        if d.connection_type and "connection_type" in keys:
            custom[keys["connection_type"]] = d.connection_type
        if d.win11_capable and "win11_capable" in keys:
            custom[keys["win11_capable"]] = WIN11.get(d.win11_capable, d.win11_capable)
        if d.last_maintenance_date and "last_maintenance_date" in keys:
            custom[keys["last_maintenance_date"]] = d.last_maintenance_date.isoformat()
        if custom != (d.custom or {}):
            Device.objects.filter(pk=d.pk).update(custom=custom)


class Migration(migrations.Migration):
    dependencies = [("inventory", "0016_custom_fields")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
