import tempfile
from datetime import datetime
from getpass import getpass
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from socle import sauvegarde
from socle.models import EmplacementSauvegarde, ReglageSauvegarde


class Command(BaseCommand):
    help = "Remplace la base et les fichiers envoyés par ceux d'une sauvegarde. Sans argument : liste les sauvegardes."

    def add_arguments(self, parser):
        parser.add_argument("sauvegarde", nargs="?", help="chemin d'un fichier, ou nom dans un des emplacements réglés")

    def handle(self, **options):
        try:
            self.restaurer(options["sauvegarde"])
        except sauvegarde.ErreurSauvegarde as e:
            raise CommandError(e)

    def disponibles(self):
        """{nom: emplacement}, la plus récente en premier. Un emplacement injoignable est signalé, sans cacher les autres."""
        try:
            emplacements = list(EmplacementSauvegarde.objects.all())
        except DatabaseError:  # serveur neuf : base encore vide
            emplacements = []
        emplacements = emplacements or [EmplacementSauvegarde(mode="local")]
        trouvees, echecs = {}, []
        for emplacement in emplacements:
            try:
                for nom in sauvegarde.lister(emplacement):
                    trouvees.setdefault(nom, emplacement)
            except sauvegarde.ErreurSauvegarde as e:
                echecs.append(f"{emplacement} : {e}")
        if len(echecs) == len(emplacements):
            raise CommandError(" ; ".join(echecs) + "\nSinon, donnez le chemin d'un fichier : python manage.py restaurer /chemin/du/fichier.sauvegarde")
        for echec in echecs:
            self.stderr.write(echec)
        return dict(sorted(trouvees.items(), reverse=True))

    def restaurer(self, voulue):
        if not voulue:
            self.stdout.write("\n".join(self.disponibles()) or "Aucune sauvegarde.")
            return
        with tempfile.TemporaryDirectory() as travail:
            chemin = Path(voulue)
            if not chemin.is_file():
                emplacement = self.disponibles().get(voulue)
                if not emplacement:
                    raise CommandError(f"Sauvegarde introuvable : {voulue}. Lancez « python manage.py restaurer » sans argument pour les lister, ou donnez le chemin d'un fichier.")
                chemin = Path(travail) / voulue
                with sauvegarde._erreurs():
                    sauvegarde.destination(emplacement).recevoir(voulue, chemin)
            self.stdout.write("La base et les fichiers actuels seront REMPLACÉS et ce qui a été saisi depuis sera perdu.")
            if input("Tapez RESTAURER pour confirmer : ") != "RESTAURER":
                raise CommandError("Abandon : rien n'a changé. Relancez la commande et tapez RESTAURER pour confirmer.")
            sauvegarde.restaurer(chemin, getpass("Phrase secrète : "))
        call_command("migrate", interactive=False, verbosity=0)
        ReglageSauvegarde.objects.update(en_cours_depuis=None)  # la sauvegarde a été prise verrou posé
        EmplacementSauvegarde.objects.update(a_vider=False)  # périmé : des sauvegardes plus récentes seraient effacées
        call_command("effacer_donnees", stdout=self.stdout)
        trouvee = sauvegarde.NOM.search(Path(voulue).name)
        date = f"le {datetime.strptime(trouvee[1], '%Y%m%d-%H%M%S'):%d/%m/%Y à %H:%M}" if trouvee else "à la date de la sauvegarde"
        self.stdout.write(f"Restauration faite.\nATTENTION : les anonymisations et effacements faits à la main après {date} sont à refaire.")
