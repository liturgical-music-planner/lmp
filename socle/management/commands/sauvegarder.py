import sys

from django.core.management.base import BaseCommand, CommandError

from socle import sauvegarde
from socle.fuseau import fuseau_de_l_instance
from socle.models import ReglageSauvegarde


class Command(BaseCommand):
    help = "Fait une sauvegarde chiffrée vers chaque emplacement réglé. Avec --si-due (cron) : seulement quand la fréquence l'exige."

    def add_arguments(self, parser):
        parser.add_argument("--si-due", action="store_true")
        parser.add_argument("--nouvelle-phrase", action="store_true", help="installe la phrase secrète lue sur l'entrée standard")

    @fuseau_de_l_instance()
    def handle(self, si_due, nouvelle_phrase, **options):
        if si_due and not sauvegarde.est_due(ReglageSauvegarde.charger()):
            return
        try:
            nom = sauvegarde.nouvelle_phrase(sys.stdin.buffer.read().decode()) if nouvelle_phrase else sauvegarde.sauvegarder(si_due)
            self.stdout.write(nom)
        except sauvegarde.ErreurSauvegarde as e:
            raise CommandError(e)
