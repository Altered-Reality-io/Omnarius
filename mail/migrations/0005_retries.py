from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("mail", "0004_sent_items")]
    operations = [
        migrations.AddField("mailmessage", "attempts", models.PositiveSmallIntegerField(default=0)),
        migrations.AddField("mailmessage", "retry_at", models.DateTimeField(blank=True, db_index=True, null=True)),
    ]
