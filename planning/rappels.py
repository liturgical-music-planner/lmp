"""Rappels automatiques : un par office, quand il entre dans le délai choisi par l'administrateur."""

import logging
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils.timezone import localdate, now
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from socle.droits import journaliser, titulaires
from socle.journal import purger
from socle.langues import plus_tard
from socle.recapitulatif import envoyer as recapituler
from socle.sauvegarde import lancer_si_due
from socle.models import Instance, Journal, Notification

from .calendrier_aelf import lancer_si_du
from .complements import RAPPELS
from .models import AvisEnAttente, Office, Poste


class RappelsMiddleware:
    # Limite : premier passage du jour plutôt qu'une tâche planifiée : les notifications ne se lisent que dans
    # l'application, le résultat est le même ; passer à une vraie tâche le jour où des emails partiront.
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            rappeler()
        return self.get_response(request)


def isoler(nom, tache, *args, **kwargs):
    """Une tâche en échec est annulée seule et notée : les autres passent, et l'application reste accessible à tous."""
    try:
        with transaction.atomic():
            tache(*args, **kwargs)
    except Exception as e:
        logging.getLogger(__name__).exception("Tâche du jour en échec : %s", nom)
        journaliser(_("Tâche du jour"), _("Erreur de l'application"), nom, type(e).__name__, Journal.Niveau.CRITICAL)


def rappeler():
    aujourdhui = localdate()
    with transaction.atomic():
        avant = Instance.objects.filter(Q(rappels_le=None) | Q(rappels_le__lt=aujourdhui))
        precedent = avant.values_list("rappels_le", flat=True).first()
        # La mise à jour conditionnelle ne réussit qu'une fois par jour, même si deux pages s'ouvrent ensemble.
        if not avant.update(rappels_le=aujourdhui):
            return
        instance = Instance.objects.get()
        isoler("purger", purger, instance)
        isoler("erase_data", call_command, "erase_data", stdout=StringIO())  # sans effet tant que l'aperçu n'est pas validé
        isoler("avis", AvisEnAttente.objects.filter(office__fin__lte=now()).delete)  # office passé : plus rien à annoncer
        isoler("recapituler", recapituler)
        transaction.on_commit(lancer_si_due)
        transaction.on_commit(lancer_si_du)

        def dates(delai):
            """Jours entrés dans le délai depuis le dernier passage."""
            debut = precedent + timedelta(days=delai + 1) if precedent else aujourdhui
            return max(debut, aujourdhui), aujourdhui + timedelta(days=delai)

        for rappel in RAPPELS:
            isoler(rappel.__module__, lambda: Notification.objects.envoyer(rappel(instance, dates)))
        if instance.rappels:
            isoler("rappels", rappeler_offices, instance, dates)


def rappeler_offices(instance, dates):
    def nouveaux(delai):
        offices = Office.objects.filter(annule=False, debut__gt=now(), debut__date__range=dates(delai))
        return offices if delai else offices.none()

    def avis(personne, texte, lien, genre, echeance=None):
        return Notification(
            destinataire=personne, texte=texte, lien=lien, genre=genre, importante=True, echeance=echeance
        )

    liste, genres = [], Notification.Genre
    vacants = Poste.objects.vacants().filter(office__in=nouveaux(instance.delai_vacants).filter(publie=True)).count()
    if vacants:
        texte = plus_tard(lambda: ngettext("%d poste reste à pourvoir pour bientôt.", "%d postes restent à pourvoir pour bientôt.", vacants) % vacants)
        liste += [avis(p, texte, reverse("accueil"), genres.EQUIPE) for p in titulaires("planning.affecter")]
    brouillons = nouveaux(instance.delai_brouillons).filter(publie=False).count()
    if brouillons:
        brouillon = plus_tard(lambda: ngettext("%d office proche est encore en brouillon.", "%d offices proches sont encore en brouillon.", brouillons) % brouillons)
        liste += [avis(p, brouillon, reverse("accueil"), genres.EQUIPE) for p in titulaires("planning.publier_planning")]
    attendus = Poste.objects.filter(
        confirme=False, personne__is_active=True, office__in=nouveaux(instance.delai_reponses).filter(publie=True)
    )
    for poste in attendus.select_related("personne", "office__type"):
        texte = plus_tard(lambda poste=poste: _("Votre réponse est attendue : %s") % poste.office.resume())
        lien = reverse("office", args=[poste.office_id])
        liste.append(avis(poste.personne, texte, lien, genres.PRESENCE, poste.office.debut))
    Notification.objects.envoyer(liste)
