from django.db import migrations, models


def messes_seulement(apps, schema_editor):
    """Les types déjà créés dont le nom n'annonce pas une messe cessent de proposer le choix ; réglable ensuite."""
    apps.get_model("planning", "TypeOffice").objects.exclude(nom__icontains="mess").update(choix_celebration=False)


class Migration(migrations.Migration):
    dependencies = [("planning", "0018_exterieur_orgue")]

    operations = [
        migrations.AddField(
            model_name="typeoffice",
            name="choix_celebration",
            field=models.BooleanField(
                default=True,
                help_text="À cocher pour les messes. Décoché : l'office suit la célébration du jour.",
                verbose_name="proposer le choix de la célébration",
            ),
        ),
        migrations.RunPython(messes_seulement, migrations.RunPython.noop),
    ]
