from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("judge", "0287_contest_ai_detection")]

    operations = [
        migrations.AddField(
            model_name="contestairesult",
            name="input_digest",
            field=models.CharField(blank=True, max_length=64),
        ),
    ]
