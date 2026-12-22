from django.db import migrations, models

from socle.fuseau import DEFAUT, du_env


def reprendre(apps, schema_editor):
    """Copie une seule fois la variable FUSEAU ; à l'installation, l'instance n'existe pas encore (voir socle/apps.py)."""
    instances = apps.get_model("socle", "Instance").objects.all()
    if instances.exists():
        instances.update(fuseau=du_env())


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0050_reglage_email'),
    ]

    operations = [
        migrations.AddField(
            model_name='instance',
            name='fuseau',
            field=models.CharField(default=DEFAUT, help_text="Heures affichées et envoyées par e-mail. Après un changement, les offices déjà saisis s'affichent décalés.", max_length=64, verbose_name='fuseau horaire'),
        ),
        migrations.RunPython(reprendre, migrations.RunPython.noop),
    ]
