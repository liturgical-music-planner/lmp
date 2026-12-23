"""Droits propres à chaque compte (`user_permissions`). Un modèle de droits (groupe) n'est qu'un gabarit, copié à l'attribution. Tout est refusé par défaut."""

from django.apps import apps
from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.models import Group, Permission
from django.db.models import Q

from .langues import langue_commune
from .models import Instance, Journal, Utilisateur


def catalogue():
    """Droits proposés par les modules de l'application (sans ceux internes à Django)."""
    return (
        Permission.objects.filter(content_type__app_label__in=settings.MODULES)
        .select_related("content_type")
        .order_by("content_type__app_label", "pk")
    )


def code(permission):
    return f"{permission.content_type.app_label}.{permission.codename}"


def par_categorie(lignes):
    """Range des couples (permission, valeur) selon les `CATEGORIES` de chaque module, dans leur ordre."""
    titres = {}
    for module in settings.MODULES:
        for titre, modeles in apps.get_app_config(module).CATEGORIES:
            titres |= {(module, modele): titre for modele in modeles}
    rangees = {titre: [] for titre in titres.values()}
    for permission, valeur in lignes:
        rangees[titres[permission.content_type.natural_key()]].append(valeur)
    return [(titre, valeurs) for titre, valeurs in rangees.items() if valeurs]


def droits(utilisateur):
    """Droits effectifs, que le compte soit actif ou non. Un administrateur a tout le catalogue, même avec des droits retirés."""
    if utilisateur.is_superuser:
        return {code(p) for p in catalogue()}
    return {code(p) for p in utilisateur.user_permissions.select_related("content_type")}


def titulaires(nom):
    """Comptes actifs qui ont ce droit (les administrateurs, tous), écrit « module.droit »."""
    module, codename = nom.split(".")
    permission = Permission.objects.get(content_type__app_label=module, codename=codename)
    return Utilisateur.objects.filter(Q(is_superuser=True) | Q(user_permissions=permission), is_active=True).distinct()


class DroitsBackend(ModelBackend):
    def get_all_permissions(self, user_obj, obj=None):
        if not user_obj.is_active or user_obj.is_anonymous or obj is not None:
            return set()
        if not hasattr(user_obj, "_droits"):
            user_obj._droits = droits(user_obj)
        return user_obj._droits


def modeles_attribues(sender, instance, action, reverse, pk_set, **kwargs):
    """Attribuer un modèle à un compte copie ses droits sur lui ; le modèle ne sert plus ensuite que de lien d'origine."""
    if action != "post_add":
        return
    comptes, groupes = (Utilisateur.objects.filter(pk__in=pk_set), [instance]) if reverse else ([instance], Group.objects.filter(pk__in=pk_set))
    donnes = Permission.objects.filter(group__in=groupes)
    for compte in comptes:
        compte.user_permissions.add(*donnes)


def donner_au_modele(groupe, permissions):
    """Nouveau droit d'un modèle de départ (installation d'un module) : il vaut aussi pour ses comptes, qui ont leurs droits propres."""
    groupe.permissions.add(*permissions)
    for compte in groupe.user_set.all():
        compte.user_permissions.add(*permissions)


def ecarts(compte):
    """Droits propres qui diffèrent de ceux de ses modèles : le compte a été personnalisé (faux sans modèle)."""
    modeles = compte.groups.all()
    return modeles.exists() and set(compte.user_permissions.all()) != set(Permission.objects.filter(group__in=modeles))


def peut_gerer(acteur, cible):
    """Prendre la main sur un compte revient à obtenir ses droits : il faut déjà les avoir tous. Un administrateur ne dépend que d'un administrateur."""
    return acteur.is_superuser or not cible.is_superuser and droits(cible) <= acteur.get_all_permissions()


def dernier_administrateur(cible):
    """Vrai si `cible` est le seul administrateur actif. Verrouille les administrateurs actifs jusqu'à la fin de la transaction : deux retraits simultanés ne passent pas."""
    actifs = Utilisateur.objects.select_for_update().filter(is_superuser=True, is_active=True).order_by("pk")
    return set(actifs.values_list("pk", flat=True)) == {cible.pk}


def journaliser(acteur, action, cible, detail="", niveau=Journal.Niveau.INFO, module="socle"):
    """Inscrit, sauf sous le niveau choisi par l'administrateur."""
    seuil = Instance.objects.values_list("journal_niveau", flat=True).first()
    if seuil and niveau < seuil:
        return
    with langue_commune():
        Journal.objects.create(
            acteur=str(acteur)[:300], action=str(action)[:300], cible=str(cible)[:300], detail=str(detail), niveau=niveau, module=module
        )
