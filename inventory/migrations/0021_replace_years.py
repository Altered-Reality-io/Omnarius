from django.db import migrations, models

# Typical life of the types Omnarius ships with. Edit them under Admin > Asset types.
YEARS = {
    "Desktop": 5, "Laptop": 5, "Server": 6, "Tablet": 4,
    "Printer": 6, "Scanner": 6, "Network device": 7, "Phone": 6,
    "Monitor": 7, "Dock": 5, "Storage": 5, "UPS": 6,
}


def fill(apps, schema_editor):
    AssetType = apps.get_model("inventory", "AssetType")
    for name, years in YEARS.items():
        AssetType.objects.filter(name=name, replace_years=None).update(replace_years=years)


class Migration(migrations.Migration):

    dependencies = [("inventory", "0020_reminders")]

    operations = [
        migrations.AddField(
            model_name="assettype",
            name="replace_years",
            field=models.PositiveSmallIntegerField(
                blank=True, null=True, verbose_name="replace after (years)",
                help_text="Typical life from purchase, for the Lifecycle report. Blank or 0: not tracked."),
        ),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
