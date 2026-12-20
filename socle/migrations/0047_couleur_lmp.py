import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("socle", "0046_sauvegardes")]

    operations = [
        migrations.AlterField(
            model_name="instance",
            name="couleur",
            field=models.CharField(default="#2b4263", max_length=7, validators=[django.core.validators.RegexValidator("^#[0-9a-fA-F]{6}\\Z", "Couleur attendue sous la forme #rrvvbb.")], verbose_name="couleur principale"),
        ),
    ]
