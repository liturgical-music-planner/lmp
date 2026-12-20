from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("socle", "0044_durees_zero_jamais")]

    operations = [
        migrations.AddField(
            model_name="instance",
            name="mineurs_desaffecter",
            field=models.BooleanField(default=False, help_text="Affectations, candidatures et réservations d'orgue à venir ; les responsables sont prévenus de ce qui est retiré. Éteint : rien n'est retiré, ils sont seulement alertés. Le passé n'est jamais touché.", verbose_name="au retrait de l'accord d'un mineur, retirer ses services à venir"),
        ),
    ]
