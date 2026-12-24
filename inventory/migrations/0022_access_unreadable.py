from django.db import migrations, models


def mark(apps, schema_editor):
    Access = apps.get_model("inventory", "RecoveryKeyAccess")
    Access.objects.filter(success=False, reason__startswith="[stored key unreadable] ").update(unreadable=True)


class Migration(migrations.Migration):

    dependencies = [("inventory", "0021_replace_years")]

    operations = [
        migrations.AddField(model_name="recoverykeyaccess", name="unreadable", field=models.BooleanField(default=False)),
        migrations.RunPython(mark, migrations.RunPython.noop),
    ]
