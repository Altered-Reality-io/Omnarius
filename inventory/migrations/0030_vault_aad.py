from django.db import migrations, models


class Migration(migrations.Migration):
    """Vaults sealed before this field existed used b"pmn-vault"; they keep it (a vault only
    opens with the bytes it was sealed with). New vaults get "omnarius-vault"."""

    dependencies = [("inventory", "0029_license_devices")]

    operations = [
        migrations.AddField("vault", "aad", models.CharField(max_length=64, default="pmn-vault", editable=False)),
        migrations.AlterField("vault", "aad", models.CharField(max_length=64, default="omnarius-vault", editable=False)),
    ]
