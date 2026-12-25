"""Départ d'une personne (compte ou extérieur) : anonymisation, l'historique reste.

La ligne reste (offices, affectations, programmes la citent) mais ne porte plus ni nom ni coordonnées : elle s'affiche « Ancien membre ».
Un module déclare sa part avec `fournisseur` (voir `planning.depart`) : une fonction `f(personne)` qui supprime ou vide ses données.
Le journal ancien peut citer la personne : il suit sa durée de conservation (voir `socle.effacement`).
"""

import secrets
from importlib import import_module

from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils.translation import gettext as _

from .langues import langue_commune
from .models import Utilisateur

FOURNISSEURS = []
MODULES = ["planning.depart", "orgues.depart"]  # un module qui porte des données de personnes ajoute le sien ici
DOMAINE = "@anonyme.invalid"


def fournisseur(fonction):
    FOURNISSEURS.append(fonction)
    return fonction


def ancien():
    return _("Ancien membre")


@langue_commune()
def anonymiser(personne):
    """Tout ou rien. Les verrous (soi-même, droits supérieurs, dernier administrateur) sont aux vues."""
    for module in MODULES:
        import_module(module)
    # Le journal dit que la fiche a changé, sans recopier le nom ni les coordonnées qu'on efface.
    personne.journal_secrets = {champ.name for champ in personne._meta.concrete_fields}
    with transaction.atomic():
        if isinstance(personne, Utilisateur):
            _compte(personne)
        else:
            personne.nom, personne.email, personne.telephone, personne.peut_reserver_orgue = ancien(), "", "", False
            personne.save()
        for f in FOURNISSEURS:
            f(personne)


def _compte(compte):
    compte.prenom, compte.nom, compte.telephone, compte.telephone_pro = "", ancien(), "", ""
    compte.email = f"ancien-{compte.pk}{DOMAINE}"
    compte.is_active = compte.is_superuser = False
    compte.set_unusable_password()
    compte.sans_notifications, compte.accord_donnees_le, compte.jeton_session = [], None, secrets.token_hex(16)
    compte.save()
    compte.groups.clear()
    compte.user_permissions.clear()
    compte.notification_set.all().delete()
    compte.second_facteur.delete() if hasattr(compte, "second_facteur") else None
    for s in Session.objects.all():
        if s.get_decoded().get("_auth_user_id") == str(compte.pk):
            s.delete()
