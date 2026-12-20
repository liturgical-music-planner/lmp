from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("socle", "0047_couleur_lmp")]

    operations = [
        migrations.AlterField(
            model_name="instance",
            name="nom",
            field=models.CharField(default="LMP", max_length=200, verbose_name="nom de l'organisation"),
        ),
    ]
