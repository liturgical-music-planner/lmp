from django.core.management.base import BaseCommand

from planning.models import doublons_email


class Command(BaseCommand):
    help = "Liste les e-mails portés par plusieurs comptes ou extérieurs. Ne modifie rien."

    def handle(self, **options):
        doublons = doublons_email()
        for email, noms in doublons:
            self.stdout.write(f"{email} : {', '.join(noms)}")
        if doublons:
            self.stderr.write("Pour corriger : changez l'adresse en trop, ou retirez la fiche en double, dans les pages « Utilisateurs » ou « Extérieurs » de l'application.")
