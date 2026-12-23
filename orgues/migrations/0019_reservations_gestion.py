from django.db import migrations

from orgues.models import empreinte_email

REGLES = {"orgue_refusee", "orgue_sans_reponse", "orgue_coordonnees", "orgue_nom"}


def etendre(apps, schema_editor):
    """Les réservations saisies par la gestion suivent les règles des demandes publiques.

    S'il y en a, l'effacement déjà activé pour ces règles attend un nouvel aperçu : l'administrateur ne les y avait pas vues.
    """
    Reservation = apps.get_model("orgues", "Reservation")
    saisies = Reservation.objects.filter(publique=False, personne=None, exterieur=None, entretien=None)
    if not saisies.exists():
        return
    for r in saisies.exclude(email=""):
        r.empreinte = empreinte_email(r.email)
        r.save(update_fields=["empreinte"])
    for instance in apps.get_model("socle", "Instance").objects.all():
        instance.apercu_regles = [cle for cle in instance.apercu_regles if cle not in REGLES]
        instance.save(update_fields=["apercu_regles"])


class Migration(migrations.Migration):

    dependencies = [
        ("orgues", "0018_empreinte"),
        ("socle", "0041_apercu_regles"),
    ]

    operations = [migrations.RunPython(etendre, migrations.RunPython.noop)]
