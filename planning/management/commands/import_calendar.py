from django.core.management.base import BaseCommand

from planning.calendrier_aelf import lire_calendrier
from socle.fuseau import fuseau_de_l_instance


class Command(BaseCommand):
    help = "Lit le calendrier d'AELF, s'il y a une période demandée ou des jours nouveaux (lancé chaque heure par le conteneur). Ne change pas le calendrier : les différences attendent un accord."

    @fuseau_de_l_instance()
    def handle(self, **options):
        lire_calendrier()
