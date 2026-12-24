"""Qui parle derrière un assistant : un jeton OAuth, toujours celui d'un administrateur de l'application.

Un jeton n'est lu que dans l'en-tête `Authorization`, jamais dans une adresse ; la base n'en garde que l'empreinte.
"""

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

LECTURE, ECRITURE = "read", "write"
OUBLI = timedelta(days=7)  # application enregistrée dont personne ne se sert


def empreinte(jeton):
    return sha256(jeton.encode()).hexdigest()


@dataclass(frozen=True)
class Acces:
    compte: Utilisateur
    ecriture: bool  # portée du jeton ; l'interrupteur de l'instance et les droits du compte s'y ajoutent
    assistant: str  # nom montré au journal


def identifier(request):
    """L'accès donné par le jeton de la requête, ou None. La session du navigateur ne compte jamais."""
    genre, _espace, clair = request.headers.get("Authorization", "").partition(" ")
    clair = clair.strip()
    if genre.lower() != "bearer" or not clair:
        return None
    actifs = AccessToken.objects.filter(expires__gt=now(), user__is_active=True, user__is_superuser=True)
    jeton = actifs.select_related("user", "application").filter(token_checksum=empreinte(clair)).first()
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


def tout_retirer():
    """Efface les accès OAuth de tout le monde : connecteur éteint, ou base revenue à une date où des accès révoqués vivaient encore."""
    for modele in (Grant, RefreshToken, AccessToken):
        modele.objects.all().delete()


def compte_enregistre(sender, instance, raw=False, **kwargs):
    """Désactivé, plus administrateur ou mot de passe changé : ses accès meurent pour de bon, même si le compte les retrouve un jour."""
    # `_password` : posé par `set_password` jusqu'à la fin de `save`, vide quand Django ne fait que renouveler l'empreinte.
    if not raw and (not instance.is_active or not instance.is_superuser or instance._password is not None):
        retirer(instance)


def purger(instance, dates):
    """Une fois par jour (`planning.complements.RAPPELS`)."""
    clear_expired()
    servies = [modele.objects.exclude(application=None).values("application") for modele in (Grant, RefreshToken, AccessToken)]
    oubliees = Application.objects.filter(registration_source=Application.RegistrationSource.DCR, created__lt=now() - OUBLI)
    for lignes in servies:
        oubliees = oubliees.exclude(pk__in=lignes)
    oubliees.delete()
    return []
