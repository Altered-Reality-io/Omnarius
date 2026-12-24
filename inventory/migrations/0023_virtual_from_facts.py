from django.db import migrations


def backfill(apps, schema_editor):
    """Our agents always reported "virtual" in facts, but it never reached is_virtual."""
    Device = apps.get_model("inventory", "Device")
    Device.objects.filter(facts__virtual=True, is_virtual=False).update(is_virtual=True)


class Migration(migrations.Migration):

    dependencies = [("inventory", "0022_access_unreadable")]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
