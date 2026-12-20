from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("repertoire", "0010_couplets_harmonisation_ordre"),
    ]

    operations = [
        migrations.AddField(
            model_name="chant",
            name="arrangeur_couplets",
            field=models.CharField(blank=True, max_length=200, verbose_name="arrangeur des couplets"),
        ),
        migrations.AddField(
            model_name="chant",
            name="harmonisateur_couplets",
            field=models.CharField(blank=True, max_length=200, verbose_name="harmonisation des couplets"),
        ),
        migrations.AlterField(
            model_name="chant",
            name="auteur_couplets",
            field=models.CharField(blank=True, max_length=200, verbose_name="texte des couplets"),
        ),
        migrations.AlterField(
            model_name="chant",
            name="compositeur_couplets",
            field=models.CharField(blank=True, max_length=200, verbose_name="musique des couplets"),
        ),
    ]
