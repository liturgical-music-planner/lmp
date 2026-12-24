import sys
import tempfile
from datetime import datetime
from getpass import getpass
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from assistants.acces import tout_retirer
from socle import sauvegarde
from socle.models import EmplacementSauvegarde, ReglageSauvegarde


def achever(sortie):
    """Met à niveau la base restaurée et applique ce qui a changé depuis la sauvegarde."""
    call_command("migrate", interactive=False, verbosity=0)
    tout_retirer()  # les sauvegardes d'avant `SANS_DONNEES` contiennent des accès peut-être révoqués depuis
    ReglageSauvegarde.objects.update(en_cours_depuis=None)  # la sauvegarde a été prise verrou posé
    # a_vider est périmé : des sauvegardes plus récentes seraient effacées.
    EmplacementSauvegarde.objects.update(a_vider=False, acces_partage=True)
    call_command("erase_data", stdout=sortie)


class Command(BaseCommand):
    help = "Remplace la base et les fichiers envoyés par ceux d'une sauvegarde. Sans argument : liste les sauvegardes."

    def add_arguments(self, parser):
        parser.add_argument("sauvegarde", nargs="?", help="chemin d'un fichier, ou nom dans un des emplacements réglés")
        parser.add_argument("--destination", choices=EmplacementSauvegarde.Mode.values, help="où prendre la sauvegarde, si elle est à plusieurs endroits")

    def handle(self, **options):
        for dossier in sauvegarde.anciens_fichiers():
            self.stderr.write(
                f"Une restauration a été interrompue. Les fichiers d'avant sont gardés dans {dossier}.\n"
                "Relancez une restauration jusqu'au bout : elle remet tout en ordre, puis efface ce dossier.\n"
                f"Pour en garder une copie avant : docker compose cp app:{dossier} ./anciens-fichiers"
            )
            for archive in sauvegarde.archives_gardees():
                self.stderr.write(self.reprise(archive))
        try:
            self.restaurer(options["sauvegarde"], options["destination"])
        except sauvegarde.ErreurSauvegarde as e:
            raise CommandError(e)
        except (EOFError, KeyboardInterrupt):
            suite = f"\n{texte}" if (texte := sauvegarde.suspension()) else ""
            raise CommandError(f"Interrompu : les fichiers n'ont pas changé. Relancez la commande pour restaurer.{suite}")

    def reprise(self, archive):
        return f"La sauvegarde est gardée sur le serveur. Pour reprendre : docker compose run --rm app python manage.py restore {archive}"

    def disponibles(self, voulu):
        """{nom: emplacements}, la plus récente en premier. Un emplacement injoignable est signalé, sans cacher les autres."""
        try:
            emplacements = list(EmplacementSauvegarde.objects.all())
        except DatabaseError:  # serveur neuf : base encore vide
            emplacements = []
        emplacements = emplacements or [EmplacementSauvegarde(mode="local")]
        regles = ", ".join(e.mode for e in emplacements)
        emplacements = [e for e in emplacements if voulu in (None, e.mode)]
        if not emplacements:
            raise CommandError(f"L'emplacement « {voulu} » n'est pas réglé. Choisissez parmi : {regles} ; ou donnez le chemin d'un fichier.")
        trouvees, echecs = {}, []
        for emplacement in emplacements:
            try:
                for nom in sauvegarde.lister(emplacement):
                    trouvees.setdefault(nom, []).append(emplacement)
            except sauvegarde.ErreurSauvegarde as e:
                echecs.append(f"{emplacement} : {e}")
        if len(echecs) == len(emplacements):
            raise CommandError(" ; ".join(echecs) + "\nSinon, donnez le chemin d'un fichier : python manage.py restore /chemin/du/fichier.sauvegarde")
        for echec in echecs:
            self.stderr.write(echec)
        return dict(sorted(trouvees.items(), reverse=True))

    def restaurer(self, voulue, voulu):
        if not voulue:
            lignes = [f"{nom}  ({', '.join(e.mode for e in ou)})" for nom, ou in self.disponibles(voulu).items()]
            self.stdout.write("\n".join(lignes) or "Aucune sauvegarde.")
            return
        if not sys.stdin.isatty():
            raise CommandError(
                "La restauration demande une confirmation et la phrase secrète au clavier, et il n'y a pas de terminal. Rien n'a changé.\n"
                f"Relancez sans l'option -T, dans un terminal : docker compose run --rm app python manage.py restore {voulue}"
            )
        with sauvegarde.restauration_unique():
            self.remplacer(voulue, voulu)

    def remplacer(self, voulue, voulu):
        ailleurs, telechargee = "", False
        reprise = "Pour reprendre, relancez la même commande."
        # Dans les fichiers envoyés : la copie y sera gardée jusqu'à la réussite (sauvegarde.ARCHIVE).
        with sauvegarde._erreurs(), tempfile.TemporaryDirectory(prefix=sauvegarde.TEMPORAIRE, dir=settings.MEDIA_ROOT, ignore_cleanup_errors=True) as travail:
            chemin = Path(voulue)
            try:
                if voulu or not chemin.is_file():
                    emplacement, *autres = self.disponibles(voulu).get(voulue) or [None]
                    if not emplacement:
                        raise CommandError(f"Sauvegarde introuvable : {voulue}. Lancez « python manage.py restore » sans argument pour les lister, ou donnez le chemin d'un fichier.")
                    if autres:
                        ailleurs = f"\nLa même sauvegarde existe ailleurs : python manage.py restore {voulue} --destination {autres[0].mode}"
                    self.stdout.write(f"Sauvegarde prise dans : {emplacement}.")
                    chemin = Path(travail) / voulue
                    with sauvegarde._erreurs():
                        sauvegarde.destination(emplacement).recevoir(voulue, chemin)
                    telechargee = True
                    reprise = self.reprise(Path(settings.MEDIA_ROOT, sauvegarde.ARCHIVE, voulue))
                self.stdout.write("La base et les fichiers actuels seront REMPLACÉS et ce qui a été saisi depuis sera perdu.")
                self.stdout.write("L'application doit être arrêtée : docker compose stop app")
                if input("Tapez RESTAURER pour confirmer : ") != "RESTAURER":
                    raise CommandError("Abandon : rien n'a changé. Relancez la commande et tapez RESTAURER pour confirmer.")
                sauvegarde.restaurer(chemin, getpass("Phrase secrète : "), garder=telechargee)
            except sauvegarde.RestaurationInterrompue as e:
                raise CommandError(f"{e}\n{reprise}")
            except sauvegarde.ErreurSauvegarde as e:
                raise CommandError(f"{e}\nRien n'a changé : la base et les fichiers sont ceux d'avant.{ailleurs}")
        try:
            achever(self.stdout)
        except (Exception, KeyboardInterrupt) as e:
            raise CommandError(
                f"La base et les fichiers de la sauvegarde sont en place, mais leur mise à jour n'est pas finie ({type(e).__name__} : {e}).\n"
                f"{reprise}\nSi l'erreur revient, consultez le journal : docker compose logs app"
            ) from e
        trouvee = sauvegarde.NOM.search(Path(voulue).name)
        date = f"le {datetime.strptime(trouvee[1], '%Y%m%d-%H%M%S'):%d/%m/%Y à %H:%M}" if trouvee else "à la date de la sauvegarde"
        self.stdout.write(
            f"Restauration faite.\nATTENTION : les anonymisations et effacements faits à la main après {date} sont à refaire.\n"
            "Les emplacements et la phrase secrète des sauvegardes sont redevenus ceux de cette date.\n"
            "Les assistants (connecteur MCP) ont perdu leur accès : chaque administrateur doit autoriser les siens de nouveau.\n"
            "Les envois de sauvegardes sont SUSPENDUS : rien ne sera envoyé ni effacé avant votre accord. Démarrez l'application (docker compose up -d), puis ouvrez Réglages › Sauvegardes :\n"
            "- vraie instance : vérifiez les emplacements, puis cliquez sur « Reprendre les envois » ;\n"
            "- copie d'essai : retirez les emplacements. L'accès de la vraie instance à Nextcloud, à Dropbox ou à Google Drive n'est pas coupé."
        )
        try:
            sauvegarde.effacer_restes()
        except sauvegarde.ErreurSauvegarde as e:
            raise CommandError(
                f"La restauration est complète, mais les fichiers remplacés n'ont pas pu être effacés, et aucune sauvegarde ne partira avant. {e}\n"
                f"Effacez-les : docker compose run --rm -u root app sh -c 'rm -rf {settings.MEDIA_ROOT}/{sauvegarde.TEMPORAIRE}*'"
            )
