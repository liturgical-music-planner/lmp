from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import transaction

from socle.apps import MAITRE, TECHNIQUE
from socle.droits import journaliser
from socle.liens import chemin_acces
from socle.models import Journal, SecondFacteur, Utilisateur


class Command(BaseCommand):
    help = "Crée le premier compte, ou le rend administrateur (tous les droits) et lui redonne un accès."

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--first-name", default="")
        parser.add_argument("--last-name", default="")
        parser.add_argument("--remove-two-factor", action="store_true", help="Retire aussi la double authentification du compte (dépannage).")

    @transaction.atomic
    def handle(self, email, first_name, last_name, remove_two_factor=False, **options):
        try:
            validate_email(email)
        except ValidationError as erreur:
            raise CommandError(f"{erreur.messages[0]} Exemple : python manage.py create_admin prenom.nom@exemple.org")
        compte = Utilisateur.objects.filter(email__iexact=email).first()
        if compte is None:
            compte = Utilisateur(email=email, prenom=first_name, nom=last_name)
            compte.set_unusable_password()
        compte.is_active = True
        compte.is_superuser = True
        compte.save()
        compte.groups.add(*Group.objects.filter(name__in=[TECHNIQUE, MAITRE]))
        journaliser("ligne de commande", "Compte rendu administrateur", compte, niveau=Journal.Niveau.WARNING)
        if remove_two_factor and SecondFacteur.objects.filter(utilisateur=compte).delete()[0]:
            journaliser("ligne de commande", "Double authentification retirée", compte, niveau=Journal.Niveau.WARNING)
        self.stdout.write(f"Lien d'accès, valable 3 jours :\n{settings.URL_PUBLIQUE}{chemin_acces(compte)}")
