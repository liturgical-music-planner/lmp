import logging
from os import environ

import django.core.validators
from django.conf import settings
from django.db import migrations, models

from socle.chiffrement import chiffrer


def reprendre(apps, schema_editor):
    """Copie une seule fois les variables SMTP_* ; ensuite, elles sont ignorées."""
    hote = environ.get("SMTP_HOTE", "")
    if not hote or settings.DEMO:
        return
    port = environ.get("SMTP_PORT") or "587"
    try:
        numero = int(port)
        if not 1 <= numero <= 65535:
            raise ValueError
    except ValueError:
        numero = 587
        logging.getLogger(__name__).warning("SMTP_PORT invalide (%s) : port 587 enregistré, à vérifier dans les Réglages", port)
    apps.get_model("socle", "ReglageEmail").objects.create(
        pk=1,
        hote=hote,
        port=numero,
        identifiant=environ.get("SMTP_UTILISATEUR", ""),
        mot_de_passe=chiffrer(environ.get("SMTP_MDP", "")),
        expediteur=environ.get("SMTP_EXPEDITEUR", ""),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('socle', '0049_libelles_copies'),
    ]

    operations = [
        migrations.CreateModel(
            name='ReglageEmail',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('hote', models.CharField(blank=True, max_length=255, verbose_name='serveur')),
                ('port', models.PositiveIntegerField(default=587, validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(65535)], verbose_name='port')),
                ('identifiant', models.CharField(blank=True, max_length=320, verbose_name='identifiant')),
                ('mot_de_passe', models.TextField(blank=True, editable=False, verbose_name='mot de passe')),
                ('expediteur', models.CharField(blank=True, max_length=320, verbose_name='expéditeur')),
            ],
            options={
                'verbose_name': "serveur d'e-mails",
                'default_permissions': (),
            },
        ),
        migrations.RunPython(reprendre, migrations.RunPython.noop),
    ]
