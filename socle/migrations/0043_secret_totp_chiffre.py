from django.db import migrations, models

from socle.chiffrement import chiffrer, dechiffrer


def _convertir(apps, convertir):
    for sf in apps.get_model("socle", "SecondFacteur").objects.exclude(secret=""):
        sf.secret = convertir(sf.secret)
        sf.save(update_fields=["secret"])


def chiffrer_les_secrets(apps, schema_editor):
    _convertir(apps, chiffrer)


def dechiffrer_les_secrets(apps, schema_editor):
    def clair(valeur):
        texte = dechiffrer(valeur)
        if texte is None:  # annuler plutôt que perdre un second facteur
            raise ValueError("Secret TOTP indéchiffrable : remettez l'ancienne CLE_SECRETE avant de revenir en arrière.")
        return texte

    _convertir(apps, clair)


class Migration(migrations.Migration):
    dependencies = [("socle", "0042_mineurs")]

    operations = [
        migrations.AlterField("secondfacteur", "secret", models.TextField(blank=True)),
        migrations.RunPython(chiffrer_les_secrets, dechiffrer_les_secrets),
    ]
