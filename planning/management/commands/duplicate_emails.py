from django.core.management.base import BaseCommand

from planning.models import doublons_email


class Command(BaseCommand):
    help = "Liste les e-mails portés par plusieurs comptes ou extérieurs. Ne modifie rien."

    def handle(self, **options):
        for email, noms in doublons_email():
            self.stdout.write(f"{email} : {', '.join(noms)}")
