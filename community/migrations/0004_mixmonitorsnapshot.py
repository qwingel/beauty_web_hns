from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("community", "0003_alter_unbanticket_options")]

    operations = [
        migrations.CreateModel(
            name="MixMonitorSnapshot",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("sampled_at", models.PositiveBigIntegerField()),
                ("payload", models.JSONField()),
            ],
        ),
    ]
