from django.core.management.base import BaseCommand

from socle.fuseau import fuseau_de_l_instance
from socle.versions import verifier


class Command(BaseCommand):
    help = "Cherche sur GitHub si une version plus récente est publiée, une fois par jour au plus (lancé chaque heure par le conteneur). N'installe rien."

    @fuseau_de_l_instance()
    def handle(self, **options):
        verifier()
