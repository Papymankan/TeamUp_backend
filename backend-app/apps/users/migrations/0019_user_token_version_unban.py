from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("users", "0018_nullable_profile_weekly_availability")]

    operations = [
        migrations.AddField(
            model_name="user",
            name="token_version",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AlterField(
            model_name="usermoderationaction",
            name="action",
            field=models.CharField(choices=[("suspend", "Suspend"), ("unsuspend", "Unsuspend"), ("ban", "Ban"), ("unban", "Unban")], max_length=16),
        ),
    ]
