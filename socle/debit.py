"""Limites par adresse IP des pages ouvertes sans compte, et champ piège contre les robots.

Larges : toute une paroisse peut sortir par la même box. Les adresses restent en mémoire, jamais en base.
"""

from ipaddress import ip_address, ip_network

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from .droits import journaliser
from .models import Journal

ECHECS_MAX, ECHECS_DUREE = 50, 5 * 60  # mots de passe et codes refusés, tous comptes
LIENS_MAX = 60  # par heure : réservations, annulations et propositions par lien personnel
PIEGE = "ne_pas_remplir"  # nom sans rapport avec ce que les navigateurs remplissent tout seuls (voir `socle/_piege.html`)


def adresse(request):
    """L'adresse du visiteur. Seule la fin de X-Forwarded-For, écrite par nos proxys, est crue ; le début vient du client."""
    ip = request.META.get("REMOTE_ADDR", "")
    chaine = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")
    if 0 < settings.PROXYS_DE_CONFIANCE <= len(chaine):
        ip = chaine[-settings.PROXYS_DE_CONFIANCE].strip() or ip
    try:
        # En IPv6, un abonné dispose de tout un /64 : sinon il changerait d'adresse à chaque essai.
        return str(ip_network(f"{ip}/64", strict=False)) if ip_address(ip).version == 6 else ip
    except ValueError:
        return request.META.get("REMOTE_ADDR", "")


def _cle(request, objet):
    return f"ip:{objet}:{adresse(request)}"


def compter(request, objet, duree):
    cle = _cle(request, objet)
    cache.add(cle, 0, duree)
    return cache.incr(cle)


def bloque(request):
    return cache.get(_cle(request, "echecs"), 0) >= ECHECS_MAX


def echec(request):
    """Un mot de passe ou un code refusé."""
    if compter(request, "echecs", ECHECS_DUREE) == ECHECS_MAX and not settings.DEMO:  # démo : journal visible des visiteurs
        detail = _("%d essais refusés depuis une même adresse") % ECHECS_MAX
        journaliser(gettext_lazy("Sans compte"), gettext_lazy("Connexion bloquée quelques minutes"), gettext_lazy("Une adresse IP"), detail, Journal.Niveau.CRITICAL)


def trop_de_liens(request):
    """Pour les boutons d'une page à lien personnel, sans formulaire où poser le motif."""
    if compter(request, "lien", 60 * 60) <= LIENS_MAX:
        return False
    messages.error(request, _("Trop d'envois depuis votre connexion Internet. Réessayez plus tard."))
    return True


def refuser(request, form, objet, maximum, duree=60 * 60):
    """Vrai si l'envoi d'une page publique est refusé ; le motif est alors posé sur le formulaire."""
    if request.POST.get(PIEGE):
        form.add_error(None, _("Envoi refusé : un champ qui doit rester vide a été rempli. Rechargez la page et réessayez."))
    elif compter(request, objet, duree) > maximum:
        form.add_error(None, _("Trop d'envois depuis votre connexion Internet. Réessayez plus tard."))
    else:
        return False
    return True
