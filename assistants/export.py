from socle.export import fournisseur
from socle.models import Utilisateur

from .acces import applications


@fournisseur
def assistants(personne):
    if not isinstance(personne, Utilisateur):
        return {}
    return {"assistants_autorises": [a.name for a in applications(personne)]}
