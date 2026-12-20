from django.db import migrations


def reprendre(apps, schema_editor):
    """0 voulait dire « le jour même » pour trois durées ; il veut maintenant dire « jamais » : on les passe à 1 mois."""
    for instance in apps.get_model("socle", "Instance").objects.all():
        for cle in ("session_expiree", "lien_expire", "autorisation_majeur"):
            if instance.durees_donnees.get(cle) == 0:
                instance.durees_donnees[cle] = 1
        instance.save(update_fields=["durees_donnees"])


class Migration(migrations.Migration):
    dependencies = [("socle", "0043_secret_totp_chiffre")]
    operations = [migrations.RunPython(reprendre, migrations.RunPython.noop)]
