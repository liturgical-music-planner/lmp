from socle.export import date, fournisseur
from socle.models import Utilisateur

from .acces import applications
from .models import Jeton


@fournisseur
def assistants(personne):
    if not isinstance(personne, Utilisateur):
        return {}
    return {
        "jetons_assistants": [
            {"nom": j.nom, "ecriture": j.ecriture, "cree_le": date(j.cree_le), "expire_le": date(j.expire_le), "utilise_le": date(j.utilise_le)}
            for j in Jeton.objects.filter(compte=personne)
        ],
        "assistants_autorises": [a.name for a in applications(personne)],
    }
