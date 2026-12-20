from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0023_retrait_import_lectures'),
    ]

    operations = [
        migrations.AddField(
            model_name='instance',
            name='orgue_public',
            field=models.BooleanField(default=False, help_text="Une page sans compte, pour les groupes de passage : son adresse s'affiche dans « Demandes et conflits ». Chaque demande attend la réponse de la gestion des orgues.", verbose_name="formulaire public de demande d'orgue"),
        ),
    ]
