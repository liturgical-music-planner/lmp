from django.core.management.base import BaseCommand

from socle.donnees import effacer
from socle.droits import journaliser
from socle.fuseau import fuseau_de_l_instance
from socle.models import Instance


class Command(BaseCommand):
    help = "Efface les données personnelles qui ont dépassé leur durée (Réglages, Données personnelles). Sans effet tant que l'aperçu n'est pas validé. À lancer chaque jour."

    @fuseau_de_l_instance()
    def handle(self, **options):
        faits = effacer(Instance.objects.get())
        if faits is None:
            self.stdout.write("Aperçu non validé : rien n'est effacé. Validez-le dans Réglages › Données personnelles.")
            return
        if any(faits.values()):
            journaliser("effacement automatique", "Données personnelles effacées", "", ", ".join(f"{k} : {n}" for k, n in faits.items() if n))
        self.stdout.write(f"{sum(faits.values())} élément(s) traité(s).")
