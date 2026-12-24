from django.db import migrations


class Migration(migrations.Migration):
    # After 0017 moved their values into custom fields. Separate: Postgres won't alter a
    # table with pending updates from the same transaction.
    dependencies = [("inventory", "0017_pmn_fields_to_custom")]
    operations = [
        migrations.RemoveField(
            model_name='device',
            name='connection_type',
        ),
        migrations.RemoveField(
            model_name='device',
            name='last_maintenance_date',
        ),
        migrations.RemoveField(
            model_name='device',
            name='win11_capable',
        ),
    ]
