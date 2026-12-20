import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("socle", "0003_duree_des_liens"),
    ]

    operations = [
        migrations.AddField(
            model_name="instance",
            name="couleur",
            field=models.CharField(default="#0f4c5c", max_length=7, validators=[django.core.validators.RegexValidator("^#[0-9a-fA-F]{6}\\Z", "Couleur attendue sous la forme #rrvvbb.")], verbose_name="couleur principale"),
        ),
        migrations.AddField(
            model_name="instance",
            name="menu_colore",
            field=models.BooleanField(default=False, verbose_name="menu de la couleur principale"),
        ),
        migrations.AddField(
            model_name="instance",
            name="logo",
            field=models.FileField(blank=True, upload_to="", verbose_name="logo"),
        ),
    ]
