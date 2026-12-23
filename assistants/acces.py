"""Qui parle derrière un assistant : jeton personnel ou jeton OAuth, toujours celui d'un compte de l'application.

Un jeton n'est lu que dans l'en-tête `Authorization`, jamais dans une adresse ; la base n'en garde que l'empreinte.
"""

import secrets
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256

from django.conf import settings
from django.db.models import Q
from django.utils.timezone import now
from django.utils.translation import gettext as _
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken, clear_expired

from socle.double_auth import limite_obligation
from socle.models import Instance, Utilisateur

from .models import Jeton

PREFIXE = "lmp_"  # reconnu par socle/masque.py
LECTURE, ECRITURE = "read", "write"
OUBLI = timedelta(days=7)  # application enregistrée dont personne ne se sert
EXPIRES = timedelta(days=30)  # jeton personnel expiré, encore montré dans la liste


def empreinte(jeton):
    return sha256(jeton.encode()).hexdigest()


@dataclass(frozen=True)
class Acces:
    compte: Utilisateur
    ecriture: bool  # portée du jeton ; l'interrupteur de l'instance et les droits du compte s'y ajoutent
    assistant: str  # nom montré au journal


def creer_jeton(jeton):
    """Enregistre ce `Jeton` et renvoie sa valeur, que rien ne permet de retrouver ensuite."""
    clair = PREFIXE + secrets.token_urlsafe(32)
    jeton.empreinte = empreinte(clair)
    jeton.save()
    return clair


def identifier(request):
    """L'accès donné par le jeton de la requête, ou None. La session du navigateur ne compte jamais."""
    genre, _espace, clair = request.headers.get("Authorization", "").partition(" ")
    clair = clair.strip()
    if genre.lower() != "bearer" or not clair:
        return None
    if clair.startswith(PREFIXE):
        jeton = Jeton.objects.select_related("compte").filter(empreinte=empreinte(clair), expire_le__gt=now(), compte__is_active=True).first()
        if not jeton:
            return None
        minute = now() - timedelta(minutes=1)
        Jeton.objects.filter(Q(utilise_le=None) | Q(utilise_le__lt=minute), pk=jeton.pk).update(utilise_le=now())
        return Acces(jeton.compte, jeton.ecriture, jeton.nom)
    if not Instance.objects.values_list("oauth", flat=True).get():
        return None
    jeton = AccessToken.objects.select_related("user", "application").filter(token_checksum=empreinte(clair), expires__gt=now(), user__is_active=True).first()
    portees = jeton.scope.split() if jeton else []
    # Sans destinataire, la bibliothèque tient un jeton pour valable partout : ici, il doit nommer ce point et lui seul.
    if LECTURE not in portees or jeton.resource != [settings.POINT_MCP]:
        return None
    return Acces(jeton.user, ECRITURE in portees, str(jeton.application))


def refus(compte):
    """Pourquoi ce compte ne peut pas agir pour le moment, ou "" : ce qui bloquerait aussi ses pages."""
    limite = limite_obligation(compte)
    if limite and now() >= limite:
        return _("La double authentification est obligatoire pour ce compte : activez-la dans l'application.")
    if not compte.accord_donnees_le and Instance.objects.values_list("accord_comptes", flat=True).get():
        return _("Ce compte doit d'abord accepter l'utilisation de ses données : connectez-vous à l'application.")
    return ""


def applications(compte):
    """Celles qu'il a autorisées et qui ont encore un accès."""
    vivants = Q(pk__in=AccessToken.objects.filter(user=compte, expires__gt=now()).values("application"))
    return Application.objects.filter(vivants | Q(pk__in=RefreshToken.objects.filter(user=compte, revoked=None).values("application"))).order_by("name", "pk")


def retirer(compte, **filtre):
    """Efface les accès OAuth de ce compte (`application=…` : ceux d'une seule)."""
    for modele in (Grant, RefreshToken, AccessToken):
        modele.objects.filter(user=compte, **filtre).delete()


def compte_enregistre(sender, instance, raw=False, **kwargs):
    """Désactivé ou anonymisé : ses jetons meurent pour de bon, même s'il est réactivé un jour."""
    if not raw and not instance.is_active:
        Jeton.objects.filter(compte=instance).delete()
        retirer(instance)


def purger(instance, dates):
    """Une fois par jour (`planning.complements.RAPPELS`)."""
    clear_expired()
    Jeton.objects.filter(expire_le__lt=now() - EXPIRES).delete()
    servies = [modele.objects.exclude(application=None).values("application") for modele in (Grant, RefreshToken, AccessToken)]
    oubliees = Application.objects.filter(registration_source=Application.RegistrationSource.DCR, created__lt=now() - OUBLI)
    for lignes in servies:
        oubliees = oubliees.exclude(pk__in=lignes)
    oubliees.delete()
    return []
