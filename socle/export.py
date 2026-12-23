"""Export des données d'une personne (compte ou extérieur) : un fichier JSON, sans donnée d'autrui.

Un module déclare sa part avec `fournisseur` (voir `planning.export`) : une fonction `f(personne) -> {section: données}`.
Règle : seulement ce qui concerne la personne ; jamais le nom ni les coordonnées d'une autre.
"""

import json
from importlib import import_module

from django.utils.timezone import now
from django.utils.translation import gettext as _

from .models import Utilisateur

FOURNISSEURS = []
MODULES = ["planning.export", "orgues.export", "assistants.export"]  # un module qui porte des données de personnes ajoute le sien ici


def fournisseur(fonction):
    FOURNISSEURS.append(fonction)
    return fonction


def date(valeur):
    return valeur.isoformat() if valeur else None


def profil(personne):
    if not isinstance(personne, Utilisateur):
        return {"profil": {"nom": personne.nom, "email": personne.email, "telephone": personne.telephone}}
    return {
        "profil": {
            "prenom": personne.prenom,
            "nom": personne.nom,
            "email": personne.email,
            "telephone": personne.telephone,
            "telephone_professionnel": personne.telephone_pro,
            "actif": personne.is_active,
            "compte_cree_le": date(personne.cree_le),
            "debut_de_semaine": personne.debut_semaine,
            "notifications_desactivees": personne.sans_notifications,
            "urgentes_quand_meme": personne.urgentes,
        },
        "droits": {
            "modeles": [g.name for g in personne.groups.all()],
            "droits": sorted(_(p.name) for p in personne.user_permissions.all()),
            "administrateur": personne.is_superuser,
        },
        "accords": {"donnees_accordees_le": date(personne.accord_donnees_le)},
        # Le texte est omis : il peut citer d'autres personnes.
        "notifications": [
            {"date": date(n.date), "genre": n.genre, "lue": n.lue, "importante": n.importante}
            for n in personne.notification_set.all()
        ],
    }


def exporter(personne):
    for module in MODULES:
        import_module(module)
    donnees = {"exporte_le": date(now()), **profil(personne)}
    for f in FOURNISSEURS:
        donnees |= f(personne)
    return json.dumps(donnees, ensure_ascii=False, indent=2)
