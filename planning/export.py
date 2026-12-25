from socle.export import date, fournisseur
from socle.models import Utilisateur

from .models import Absence, Autorisation, Candidature, Habitude, Poste


def champ(personne):
    return "personne" if isinstance(personne, Utilisateur) else "exterieur"


@fournisseur
def planning(personne):
    f = {champ(personne): personne}
    donnees = {
        "fonctions": [x.nom for x in personne.competences.all()],
        "offices": [
            {"office": p.office.resume(), "fonction": str(p.fonction), "confirme": p.confirme}
            for p in Poste.objects.filter(**f).select_related("office__type", "fonction")
        ],
        "candidatures": [
            {"office": c.office.resume(), "fonction": str(c.fonction)}
            for c in Candidature.objects.filter(**f).select_related("office__type", "fonction")
        ],
        "habitudes": [
            {"fonction": str(h.fonction), "type": str(h.type), "quand": h.quand, "debut": date(h.debut), "fin": date(h.fin)}
            for h in Habitude.objects.filter(**f).select_related("fonction", "type")
        ],
    }
    donnees["mineur"] = {"mineur": personne.mineur, "majeur_le": date(personne.majeur_le)}
    if a := Autorisation.objects.filter(**f).first():  # le document n'est pas exporté (sensible, à la garde de l'établissement)
        donnees["mineur"]["autorisation"] = {"responsable": a.responsable, "contact": a.contact, "signee_le": date(a.signee_le), "retiree_le": date(a.retiree_le)}
    if isinstance(personne, Utilisateur):
        donnees["absences"] = [
            {"debut": date(a.debut), "fin": date(a.fin), "motif": a.motif, "etat": a.etat} for a in Absence.objects.filter(personne=personne)
        ]
    return donnees
