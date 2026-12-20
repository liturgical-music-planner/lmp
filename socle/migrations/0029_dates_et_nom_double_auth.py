from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("socle", "0028_mise_en_page_emails")]

    operations = [
        migrations.AddField("secondfacteur", "email_depuis", models.DateTimeField(blank=True, null=True)),
        migrations.AddField("secondfacteur", "application_depuis", models.DateTimeField(blank=True, null=True)),
        migrations.AddField("secondfacteur", "application_nom", models.CharField(blank=True, max_length=40)),
    ]
