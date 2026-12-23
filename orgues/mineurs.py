"""Accord retiré pour un mineur : ses réservations d'orgue à venir disparaissent (voir `planning.mineurs`)."""

from django.utils.timezone import now
from django.utils.translation import gettext as _

from planning.mineurs import retrait
from socle.droits import titulaires
from socle.langues import plus_tard

from .models import Reservation
from .views import prevenir


@retrait
def reservations(acteur, cible, champ):
    liste = list(Reservation.objects.filter(**{champ: cible}, debut__gt=now(), refusee=False).select_related("orgue"))
    for r in liste:
        texte = plus_tard(lambda: _("Autorisation de mineur retirée : réservation d'orgue de %(personne)s supprimée : %(creneau)s") % {"personne": cible, "creneau": r})
        prevenir(titulaires("orgues.gerer_orgues"), acteur, texte, "orgues", importante=True, echeance=r.debut)
        r.delete()
    return len(liste)
