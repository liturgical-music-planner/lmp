from socle.export import date, fournisseur
from socle.models import Utilisateur

from .models import Reservation, Signalement


@fournisseur
def orgues(personne):
    champ = "personne" if isinstance(personne, Utilisateur) else "exterieur"
    return {
        "demandes_orgue": [
            {
                "orgue": str(r.orgue), "debut": date(r.debut), "fin": date(r.fin), "nature": r.nature, "motif": r.motif,
                "contact": r.contact, "email": r.email, "note": r.note, "acceptee": r.acceptee, "refusee": r.refusee,
                "annulee": r.annulee, "suivi": r.suivi, "groupe": r.groupe, "accord_donne_le": date(r.accord_le),
            }
            for r in Reservation.objects.filter(**{champ: personne}).select_related("orgue")
        ],
        "signalements": [
            {"orgue": str(s.orgue), "date": date(s.date), "nom": s.nom, "texte": s.texte, "notes": s.notes, "accord_donne_le": date(s.accord_le)}
            for s in Signalement.objects.filter(auteur=personne).select_related("orgue")
        ]
        if isinstance(personne, Utilisateur)
        else [],
    }
