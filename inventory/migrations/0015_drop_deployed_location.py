from django.db import migrations


class Migration(migrations.Migration):
    # After 0014 has folded it into location / status. Its own migration: Postgres won't
    # alter a table that has pending updates from the same transaction.
    dependencies = [("inventory", "0014_fold_locations")]
    operations = [migrations.RemoveField(model_name="device", name="deployed_location")]
