"""Récapitulatif hebdomadaire : à jour fixe, chacun reçoit en une notification les changements qui touchent sa semaine à venir.

Source : les notifications importantes de présence (« votre poste a changé », « office annulé »…) reçues depuis le dernier récapitulatif,
dont l'échéance tombe dans les sept jours qui viennent. Qui a décoché ce genre dans son profil n'en reçoit pas (`Notification.objects.envoyer`).
"""

from datetime import timedelta

from django.db.models import Q
from django.urls import reverse
from django.utils.timezone import localdate, now
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from .langues import plus_tard
from .models import Instance, Notification, Utilisateur

MAX_LIGNES = 8  # au-delà : « et x autres »


def texte(lignes, total):
    """Une ligne par changement, bornée ; `lignes` : les premiers, `total` : leur nombre réel."""
    titre = ngettext("%d changement dans votre semaine à venir depuis la publication :", "%d changements dans votre semaine à venir depuis la publication :", total) % total
    suite = [_("et %d autres") % (total - len(lignes))] if total > len(lignes) else []
    return "\n".join([titre, *lignes, *suite])


def envoyer():
    """Un récapitulatif par personne concernée, une seule fois à chaque jour choisi (même si personne ne s'est connecté ce jour-là)."""
    aujourdhui = localdate()
    jour = Instance.objects.values_list("recap_jour", flat=True).get()
    dernier = aujourdhui - timedelta(days=(aujourdhui.weekday() - jour) % 7)
    # La mise à jour conditionnelle ne réussit qu'une fois, même si deux pages s'ouvrent ensemble.
    if not Instance.objects.filter(Q(recap_le=None) | Q(recap_le__lt=dernier)).update(recap_le=dernier):
        return
    depuis, horizon = now() - timedelta(days=7), now() + timedelta(days=7)
    avis = []
    for personne in Utilisateur.objects.filter(is_active=True):
        changements = personne.notification_set.filter(
            genre=Notification.Genre.PRESENCE, importante=True, date__gte=depuis, echeance__gt=now(), echeance__lte=horizon
        )
        textes = changements.order_by("texte").values_list("texte", flat=True).distinct()  # un même texte reçu deux fois ne compte qu'une fois
        if total := textes.count():
            avis.append(Notification(destinataire=personne, texte=plus_tard(lambda t=list(textes[:MAX_LIGNES]), n=total: texte(t, n)), lien=reverse("accueil"), genre=Notification.Genre.RECAP))
    Notification.objects.envoyer(avis)
