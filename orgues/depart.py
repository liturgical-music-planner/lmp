from socle.depart import fournisseur
from socle.langues import langue_commune
from socle.models import Utilisateur

from .effacement import EFFACE, UTILISATEUR_EFFACE
from .effacement import effacer_signalements
from .models import Reservation, Signalement


@fournisseur
def orgues(personne):
    """Coordonnées et nom saisis sur ses demandes effacés ; le créneau reste."""
    champ = "personne" if isinstance(personne, Utilisateur) else "exterieur"
    Reservation.objects.filter(**{champ: personne}).update(email="", contact="", note="", groupe=EFFACE, motif="", suivi="", empreinte="")
    if isinstance(personne, Utilisateur):
        propres = Signalement.objects.filter(auteur=personne)
        effacer_signalements(propres)  # nom et photos
        with langue_commune():
            propres.update(texte=str(UTILISATEUR_EFFACE), notes="", precisions=[])
