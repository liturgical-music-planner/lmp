from django.db import migrations, models


def garder_allumee(apps, schema_editor):
    """Une instance déjà installée garde ses langues par office ; à l'installation, l'instance n'existe pas encore (voir socle/apps.py)."""
    apps.get_model("socle", "Instance").objects.update(langues_offices=True)


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0058_icone_onglet'),
    ]

    operations = [
        migrations.AddField(
            model_name='instance',
            name='langues_offices',
            field=models.BooleanField(default=False, help_text="Coché : les langues se choisissent pour chaque office et chaque type d'office. Décoché : elles ne sont ni demandées ni affichées ; celles déjà notées sont gardées. Sans effet sur le répertoire.", verbose_name='offices en plusieurs langues'),
        ),
        migrations.AddField(
            model_name='instance',
            name='langue_unique',
            field=models.CharField(default='FR', help_text='Donnée à chaque nouvel office quand la case ci-dessus est décochée.', max_length=10, verbose_name='langue des offices'),
        ),
        migrations.RunPython(garder_allumee, migrations.RunPython.noop),
    ]
