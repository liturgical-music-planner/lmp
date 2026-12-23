"""Langue de l'application : celle de l'instance (réglages), celle de chacun (profil), sinon celle du navigateur.

Ce que tous partagent (journal, jours liturgiques, données de départ) suit la langue de l'instance.
Un texte destiné à quelqu'un d'autre se compose dans la sienne : le donner à traduire avec `plus_tard`.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache

from django.conf import settings
from django.utils.cache import patch_vary_headers
from django.utils.functional import lazy
from django.utils.translation import get_language, get_supported_language_variant, gettext, override, pgettext
from django.utils.translation.trans_real import parse_accept_lang_header

CODES = [code for code, _nom in settings.LANGUAGES]
_instance = ContextVar("langue_instance", default=None)


def NN(un, plusieurs):
    """Singulier et pluriel à relever pour la traduction, donnés plus tard à `ngettext`."""
    return un, plusieurs


def NP(_contexte, texte):
    """Texte à relever avec son contexte, donné plus tard à `pgettext`."""
    return texte


def plus_tard(fonction):
    """Texte composé seulement à la lecture, dans la langue active à ce moment-là."""
    return lazy(fonction, str)()


def langue_instance():
    from .models import Instance

    return _instance.get() or Instance.objects.values_list("langue", flat=True).first() or settings.LANGUAGE_CODE


def langue_de(personne):
    """Un extérieur n'a pas de préférence : celle de l'instance."""
    return getattr(personne, "langue", "") or langue_instance()


@contextmanager
def activer_instance(langue):
    """Retient la langue de l'instance le temps d'une page ou d'une commande, et l'active."""
    jeton = _instance.set(langue)
    try:
        with override(langue or settings.LANGUAGE_CODE):
            yield
    finally:
        _instance.reset(jeton)


@contextmanager
def langue_commune():
    """Aussi utilisable en décorateur, pour ce que tous partagent."""
    with activer_instance(langue_instance()):
        yield


def du_navigateur(request):
    """Première langue du navigateur que l'application connaît, ou ''."""
    for code, _poids in parse_accept_lang_header(request.META.get("HTTP_ACCEPT_LANGUAGE", "")):
        try:
            return get_supported_language_variant(code)
        except LookupError:
            continue
    return ""


def choisir_langue(get_response):
    def middleware(request):
        connecte = request.user.is_authenticated
        with override(langue_de(request.user) if connecte else du_navigateur(request) or langue_instance()):
            reponse = get_response(request)
            reponse.headers.setdefault("Content-Language", get_language())
        if not connecte:
            patch_vary_headers(reponse, ("Accept-Language",))
        return reponse

    return middleware


# Données de départ


def dans_chaque_langue(fonction):
    """Les résultats de cette fonction dans toutes les langues de l'application."""
    resultats = set()
    for code in CODES:
        with override(code):
            resultats.add(str(fonction()))
    return resultats


@cache
def traductions(texte, contexte=None):
    """Ce texte français et ses traductions : un nom de départ se reconnaît quelle que soit la langue d'installation."""
    return dans_chaque_langue(lambda: pgettext(contexte, texte) if contexte else gettext(texte)) | {texte}


MODELE = "modèle de droits"
FONCTION = "fonction"
TYPE = "type d'office"
MOMENT = "moment de la célébration"


def modele_de_depart(using, nom):
    """Modèle de droits créé à l'installation, retrouvé sous le nom qu'il porte."""
    from django.contrib.auth.models import Group

    return Group.objects.using(using).filter(name__in=traductions(nom, MODELE)).first()


def traduire_depart(langue):
    """Assistant d'installation seulement : les données de départ, créées en français par `migrate`, prennent cette langue.

    Un nom que quelqu'un a déjà changé reste tel quel.
    """
    from django.contrib.auth.models import Group

    from planning.apps import FONCTIONS, PLURIELS, TYPES
    from planning.calendrier_base import base, modifiee
    from planning.models import Celebration, Fonction, TypeOffice
    from repertoire.apps import MOMENTS
    from repertoire.models import Moment, Temps

    from .apps import MODELES

    lots = [
        (Group, "name", MODELE, MODELES),
        (Fonction, "nom", FONCTION, FONCTIONS),
        (TypeOffice, "nom", TYPE, TYPES),
        (TypeOffice, "pluriel", TYPE, PLURIELS.values()),
        (Moment, "nom", MOMENT, MOMENTS),
    ]
    with override("fr"):
        lots.append((Temps, "nom", None, [str(s.label) for s in Temps.Saison]))
    with override(langue):
        for modele, champ, contexte, noms in lots:
            for nom in noms:
                nouveau = pgettext(contexte, nom) if contexte else gettext(nom)
                if not modele.objects.filter(**{champ: nouveau}).exists():  # deux noms traduits pareil : le second reste
                    modele.objects.filter(**{f"{champ}__in": traductions(nom, contexte)}).update(**{champ: nouveau})
        for c in Celebration.objects.exclude(cle=None):
            if not modifiee(c):
                Celebration.objects.filter(pk=c.pk).update(nom=gettext(base()[c.cle].nom))
