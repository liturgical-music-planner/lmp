from django.db import migrations


def ranger(apps, schema_editor):
    """Un rang déjà choisi à la main (autre que celui par défaut) est gardé."""
    apps.get_model("planning", "Fonction").objects.filter(nom="Animateur", ordre=10).update(ordre=0)


class Migration(migrations.Migration):
    dependencies = [("planning", "0008_types_et_fonctions")]
    operations = [migrations.RunPython(ranger, migrations.RunPython.noop)]
