from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0003_remove_user_beauty_bans_admin_id_user_steam_id")]

    operations = [
        migrations.AddField(
            model_name="user",
            name="steam_nickname",
            field=models.TextField(blank=True, db_default="", editable=False),
        ),
    ]
