"""Noms des jours liturgiques : liste ordonnée, et reconnaissance d'un nom écrit autrement."""

import re
import unicodedata
from datetime import date
from functools import lru_cache

from .liturgie import Regle, avent, bapteme, date_dans, dimanche_avant, jours, paques, saison, temporal
from .models import Celebration

SAISONS = ["avent", "noel", "careme", "sainte", "paques", "ordinaire"]
SANCTORAL = len(SAISONS)  # fêtes à date fixe, après tous les temps
VIDES = set("a au aux d de des du en et l la le les un une fete solennite memoire".split())
# Noms courants, proposés aussi, puis remplacés par celui du calendrier.
COURANTS = {"Noël": "Nativité du Seigneur", "Pâques": "Dimanche de Pâques", "Toussaint": "Tous les Saints"}
# `(?<!\s)` : sans lui, une longue suite d'espaces coûte un temps quadratique.
ANNEE = re.compile(r"(?<!\s),?\s*\(?ann[ée]e\s+(a|b|c|paire|impaire)\)?\s*$", re.IGNORECASE)


def simple(texte):
    """Sans accents ni majuscules, pour comparer."""
    return "".join(c for c in unicodedata.normalize("NFD", texte.casefold()) if not unicodedata.combining(c))


def mots(texte):
    """Mots qui comptent : « 2e lundi de l'Avent » donne {2, lundi, avent}."""
    texte = re.sub(r"\b(\d+)(?:ere|er|re|eme|e|nde|nd)\b", r"\1", simple(texte).replace("premier ", "1 "))
    return set(re.findall(r"[^\W_]+", texte)) - VIDES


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


@lru_cache(maxsize=1)
def noms_du_temps():
    noms = {}
    for n in range(12 * 366):  # assez d'années pour que chaque jour possible se présente
        jour = date(2020, 1, 1) + jours(n)
        nom = temporal(jour).nom
        if nom.endswith("décembre"):  # « Jeudi 17 décembre » : le jour de la semaine change chaque année
            nom = nom.split(" ", 1)[1]
        noms.setdefault(nom, rang(jour))
    return noms


def noms_liturgiques():
    """{nom: rang}, dans l'ordre de l'année liturgique ; les fêtes à date fixe suivent, selon leur date."""
    noms = dict(noms_du_temps())
    for c in Celebration.objects.all():
        fixe = c.regle in (Regle.FIXE, Regle.FIXE_APRES)
        jour = None if fixe else date_dans(c, 2027)
        noms.setdefault(c.nom, rang(jour) if jour else (SANCTORAL, (c.mois or 12) * 31 + (c.jour or 31)))
    noms |= {court: noms[nom] for court, nom in COURANTS.items() if nom in noms}
    return dict(sorted(noms.items(), key=lambda x: (x[1], x[0])))


def reconnaitre(texte, noms):
    """Nom du calendrier que désigne ce texte, avec son année éventuelle ; None s'il y a un doute."""
    annee = ANNEE.search(texte)
    cherches = mots(texte[: annee.start()] if annee else texte)
    if not cherches:
        return None
    trouves = {nom: m for nom in noms if cherches <= (m := mots(nom))}
    exacts = [nom for nom, m in trouves.items() if m == cherches] or list(trouves)
    if len(exacts) != 1:
        return None
    nom = COURANTS.get(exacts[0], exacts[0])
    if not annee:
        return nom
    return f"{nom}, année {annee[1].upper() if len(annee[1]) == 1 else annee[1].lower()}"
