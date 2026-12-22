"""Fuseau horaire de l'instance : réglé en base, activé pour chaque page et chaque commande."""

import logging
from contextlib import contextmanager
from functools import cache
from os import environ
from zoneinfo import available_timezones

from django.utils import timezone

DEFAUT = "Europe/Paris"


@cache
def valides():
    return sorted(available_timezones() - {"localtime", "Factory"})


def du_env():
    """Ancienne variable FUSEAU : lue une seule fois (mise à jour ou installation), ignorée ensuite."""
    nom = environ.get("FUSEAU", "")
    if nom in valides():
        return nom
    if nom:
        logging.getLogger(__name__).warning("FUSEAU invalide (%s) : %s enregistré, à vérifier dans les Réglages", nom, DEFAUT)
    return DEFAUT


@contextmanager
def fuseau_de_l_instance():
    """Aussi utilisable en décorateur, pour ce qui tourne hors d'une requête."""
    from .models import Instance

    with timezone.override(Instance.objects.values_list("fuseau", flat=True).first()):
        yield


def activer_fuseau(get_response):
    def middleware(request):
        with fuseau_de_l_instance():
            return get_response(request)

    return middleware
