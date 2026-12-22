from django.db import migrations, models

COMMUNS = ("conservation_jours", "reussie_le", "echec_le", "echec")
DISTANTS = ("url", "identifiant", "mot_de_passe")  # le mot de passe reste chiffré tel quel


def reprendre(apps, schema_editor):
    """La destination réglée devient un emplacement ; sans destination, rien n'est activé."""
    for reglage in apps.get_model("socle", "ReglageSauvegarde").objects.exclude(destination=""):
        champs = COMMUNS + (DISTANTS if reglage.destination == "webdav" else ())
        apps.get_model("socle", "EmplacementSauvegarde").objects.create(mode=reglage.destination, **{c: getattr(reglage, c) for c in champs})


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0051_instance_fuseau'),
    ]

    operations = [
        migrations.CreateModel(
            name='EmplacementSauvegarde',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('mode', models.CharField(choices=[('local', 'Dossier du serveur'), ('nextcloud', 'Nextcloud'), ('webdav', 'WebDAV')], max_length=10, unique=True, verbose_name='mode')),
                ('conservation_jours', models.PositiveSmallIntegerField(default=30, verbose_name='conservation (jours, 0 : tout garder)')),
                ('url', models.URLField(blank=True, max_length=500, verbose_name='adresse du dossier (https)')),
                ('identifiant', models.CharField(blank=True, max_length=200, verbose_name='identifiant')),
                ('mot_de_passe', models.TextField(blank=True, editable=False, verbose_name='mot de passe')),
                ('reussie_le', models.DateTimeField(editable=False, null=True)),
                ('echec_le', models.DateTimeField(editable=False, null=True)),
                ('echec', models.TextField(blank=True, editable=False)),
                ('a_vider', models.BooleanField(default=False, editable=False)),
            ],
            options={
                'verbose_name': 'emplacement de sauvegarde',
                'ordering': ['mode'],
                'default_permissions': (),
            },
        ),
        migrations.RunPython(reprendre, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name='reglagesauvegarde',
            name='conservation_jours',
        ),
        migrations.RemoveField(
            model_name='reglagesauvegarde',
            name='destination',
        ),
        migrations.RemoveField(
            model_name='reglagesauvegarde',
            name='echec',
        ),
        migrations.RemoveField(
            model_name='reglagesauvegarde',
            name='echec_le',
        ),
        migrations.RemoveField(
            model_name='reglagesauvegarde',
            name='identifiant',
        ),
        migrations.RemoveField(
            model_name='reglagesauvegarde',
            name='mot_de_passe',
        ),
        migrations.RemoveField(
            model_name='reglagesauvegarde',
            name='reussie_le',
        ),
        migrations.RemoveField(
            model_name='reglagesauvegarde',
            name='url',
        ),
    ]
