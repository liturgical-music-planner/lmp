import sys

from django.core.management.base import BaseCommand, CommandError

from socle import sauvegarde
from socle.fuseau import fuseau_de_l_instance
from socle.models import ReglageSauvegarde


class Command(BaseCommand):
    help = "Fait une sauvegarde chiffrée vers chaque emplacement réglé. Avec --if-due (lancé chaque heure par le conteneur) : seulement quand la fréquence l'exige."

    def add_arguments(self, parser):
        parser.add_argument("--if-due", action="store_true")
        parser.add_argument("--startup", action="store_true", help="lancé par le conteneur : oublie une sauvegarde coupée par l'arrêt, sans en faire")
        parser.add_argument("--new-passphrase", action="store_true", help="installe la phrase secrète lue sur l'entrée standard")

    @fuseau_de_l_instance()
    def handle(self, if_due, startup, new_passphrase, **options):
        if startup:
            ReglageSauvegarde.objects.update(en_cours_depuis=None)
            return
        if if_due:  # lancement automatique : silencieux quand il n'y a rien à faire
            reglage = ReglageSauvegarde.charger()
            if not sauvegarde.est_due(reglage) or sauvegarde.en_cours(reglage):
                return
        try:
            nom = sauvegarde.nouvelle_phrase(sys.stdin.buffer.read().decode()) if new_passphrase else sauvegarde.sauvegarder(if_due)
            self.stdout.write(nom)
        except sauvegarde.ErreurSauvegarde as e:
            raise CommandError(e)
