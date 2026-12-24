from django.db import migrations, models


def copy_device(apps, schema_editor):
    SoftwareLicense = apps.get_model("inventory", "SoftwareLicense")
    for lic in SoftwareLicense.objects.exclude(device=None):
        lic.devices_new.add(lic.device_id)


class Migration(migrations.Migration):
    """A key can be on several PCs (a volume key; Spiceworks recorded it per install)."""

    dependencies = [("inventory", "0028_license_page")]

    operations = [
        migrations.AddField("softwarelicense", "devices_new",
                            models.ManyToManyField(blank=True, related_name="+", to="inventory.device")),
        migrations.RunPython(copy_device, migrations.RunPython.noop),
        migrations.RemoveField("softwarelicense", "device"),
        migrations.RenameField("softwarelicense", "devices_new", "devices"),
        migrations.AlterField("softwarelicense", "devices", models.ManyToManyField(
            blank=True, related_name="licenses", to="inventory.device",
            help_text="The PCs this key is activated on (Spiceworks recorded it per install)")),
    ]
