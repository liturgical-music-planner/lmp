import tempfile
from datetime import datetime
from getpass import getpass
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from socle import sauvegarde
from socle.models import ReglageSauvegarde


class Command(BaseCommand):
    help = "Remplace la base et les fichiers envoyés par ceux d'une sauvegarde. Sans argument : liste les sauvegardes."

    def add_arguments(self, parser):
        parser.add_argument("sauvegarde", nargs="?", help="chemin d'un fichier, ou nom dans la destination réglée")

    def handle(self, **options):
        try:
            self.restaurer(options["sauvegarde"])
        except sauvegarde.ErreurSauvegarde as e:
            raise CommandError(e)

    def destination_reglee(self):
        try:
            reglage = ReglageSauvegarde.objects.first()
        except DatabaseError:  # serveur neuf : base encore vide
            reglage = None
        if reglage and reglage.destination:
            return reglage
        return ReglageSauvegarde(destination="local")

    def restaurer(self, voulue):
        if not voulue:
            self.stdout.write("\n".join(sauvegarde.lister(self.destination_reglee())) or "Aucune sauvegarde.")
            return
        with tempfile.TemporaryDirectory() as travail:
            chemin = Path(voulue)
            if not chemin.is_file():
                reglage = self.destination_reglee()
                if voulue not in sauvegarde.lister(reglage):
                    raise CommandError(f"Sauvegarde introuvable : {voulue}")
                chemin = Path(travail) / voulue
                with sauvegarde._erreurs():
                    sauvegarde.destination(reglage).recevoir(voulue, chemin)
            self.stdout.write("La base et les fichiers actuels seront REMPLACÉS et ce qui a été saisi depuis sera perdu.")
            if input("Tapez RESTAURER pour confirmer : ") != "RESTAURER":
                raise CommandError("Abandon : rien n'a changé.")
            sauvegarde.restaurer(chemin, getpass("Phrase secrète : "))
        call_command("migrate", interactive=False, verbosity=0)
        ReglageSauvegarde.objects.update(en_cours_depuis=None)  # la sauvegarde a été prise verrou posé
        call_command("effacer_donnees", stdout=self.stdout)
        trouvee = sauvegarde.NOM.search(Path(voulue).name)
        date = f"le {datetime.strptime(trouvee[1], '%Y%m%d-%H%M%S'):%d/%m/%Y à %H:%M}" if trouvee else "à la date de la sauvegarde"
        self.stdout.write(f"Restauration faite.\nATTENTION : les anonymisations et effacements faits à la main après {date} sont à refaire.")
