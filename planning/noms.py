"""Noms des jours liturgiques : liste ordonnée, et reconnaissance d'un nom écrit autrement."""

import re
import unicodedata
from datetime import date
from functools import cache

from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop as N
from django.utils.translation import override

from socle.langues import CODES, activer_instance, langue_commune, langue_instance

from .liturgie import Regle, annees, avent, bapteme, date_dans, dimanche_avant, jours, paques, saison, temporal
from .models import Celebration

SAISONS = ["avent", "noel", "careme", "sainte", "paques", "ordinaire"]
SANCTORAL = len(SAISONS)  # fêtes à date fixe, après tous les temps
VIDES = set("a au aux d de des du en et l la le les un une fete solennite memoire".split())
# Les mêmes mots dans les autres langues : à la saisie seulement, AELF n'écrit qu'en français.
VIDES_AILLEURS = set("di del della dell dei il lo gli in el los las y of the and der die das des dem im und van het een".split())
# Noms courants, proposés aussi, puis remplacés par celui du calendrier.
COURANTS = {N("Noël"): N("Nativité du Seigneur"), N("Pâques"): N("Dimanche de Pâques"), N("Toussaint"): N("Tous les Saints")}


def simple(texte):
    """Sans accents ni majuscules, pour comparer."""
    return "".join(c for c in unicodedata.normalize("NFD", texte.casefold()) if not unicodedata.combining(c))


def mots(texte):
    """Mots qui comptent : « 2e lundi de l'Avent » donne {2, lundi, avent}."""
    texte = re.sub(r"\b(\d+)(?:ere|er|re|eme|e|nde|nd|st|rd|th|a|o|ª|º)\b", r"\1", simple(texte).replace("premier ", "1 "))
    return set(re.findall(r"[^\W_]+", texte)) - VIDES - VIDES_AILLEURS


@cache
def _annees():
    """Année d'un jour écrite dans chaque langue, avec et sans accents : {texte en minuscules: rang dans `annees`}."""
    trouvees = {}
    for code in CODES:
        with override(code):
            for n, texte in enumerate(annees()):
                trouvees |= {texte.casefold(): n, simple(texte): n}
    return trouvees


@cache
def _motif():
    formes = "|".join(re.escape(f).replace(r"\ ", r"\s+") for f in sorted(_annees(), key=len, reverse=True))
    # `(?<!\s)` : sans lui, une longue suite d'espaces coûte un temps quadratique.
    return re.compile(rf"(?<!\s),?\s*\(?\b({formes})\)?\s*$", re.IGNORECASE)


def separer_annee(texte):
    """(nom sans son année, rang de l'année dans `annees` ou None)."""
    trouvee = _motif().search(texte)
    return (texte[: trouvee.start()], _annees()[" ".join(trouvee[1].split()).casefold()]) if trouvee else (texte, None)


def rang(jour):
    """Place d'un jour dans l'année liturgique, la même chaque année : (temps, jour dans ce temps)."""
    temps, pq = saison(jour), paques(jour.year)
    if temps == "avent":
        n = (jour - avent(jour.year)).days
    elif temps == "noel":
        n = (jour - date(jour.year - (jour.month == 1), 12, 25)).days
    elif temps != "ordinaire":
        n = (jour - pq).days
    elif jour < pq:
        n = (jour - dimanche_avant(bapteme(jour.year))).days
    else:  # la 34e semaine précède l'Avent
        n = 34 * 7 - (avent(jour.year) - jour).days
    return SAISONS.index(temps), n


@cache
def noms_du_temps(langue):
    noms = {}
    with activer_instance(langue):
        for n in range(12 * 366):  # assez d'années pour que chaque jour possible se présente
            jour = date(2020, 1, 1) + jours(n)
            nom = temporal(jour).nom
            if jour.month == 12 and 17 <= jour.day < 25 and jour.weekday() != 6:  # « Jeudi 17 décembre » : le jour de la semaine change chaque année
                nom = nom.split(" ", 1)[1]
            noms.setdefault(nom, rang(jour))
    return noms


@langue_commune()
def courants():
    return {_(court): _(nom) for court, nom in COURANTS.items()}


def noms_liturgiques():
    """{nom: rang}, dans l'ordre de l'année liturgique ; les fêtes à date fixe suivent, selon leur date."""
    noms = dict(noms_du_temps(langue_instance()))
    for c in Celebration.objects.all():
        fixe = c.regle in (Regle.FIXE, Regle.FIXE_APRES)
        jour = None if fixe else date_dans(c, 2027)
        noms.setdefault(c.nom, rang(jour) if jour else (SANCTORAL, (c.mois or 12) * 31 + (c.jour or 31)))
    noms |= {court: noms[nom] for court, nom in courants().items() if nom in noms}
    return dict(sorted(noms.items(), key=lambda x: (x[1], x[0])))


@langue_commune()
def reconnaitre(texte, noms):
    """Nom du calendrier que désigne ce texte, avec son année éventuelle ; None s'il y a un doute."""
    texte, annee = separer_annee(texte)
    cherches = mots(texte)
    if not cherches:
        return None
    trouves = {nom: m for nom in noms if cherches <= (m := mots(nom))}
    exacts = [nom for nom, m in trouves.items() if m == cherches] or list(trouves)
    if len(exacts) != 1:
        return None
    nom = courants().get(exacts[0], exacts[0])
    return nom if annee is None else f"{nom}, {annees()[annee]}"
