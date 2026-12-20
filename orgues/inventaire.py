"""Fiche d'un orgue reprise de l'Inventaire national des orgues (textes sous Licence Ouverte 2.0), sans les photos.

Ce qui est importé est un texte français ordinaire, corrigé ensuite à la main : rien n'y est à traduire.
"""

import json
import re
from html import unescape
from http.client import HTTPException
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.utils.html import strip_tags

ADRESSE = "https://inventaire-des-orgues.fr/detail/%s/?format=json"
TAILLE_MAX = 5 * 1024 * 1024
LONGUEUR_MAX = 20_000

ETATS = {
    "tres_bon": "très bon, tout à fait jouable",
    "bon": "bon, jouable, défauts mineurs",
    "altere": "altéré, difficilement jouable",
    "degrade": "dégradé ou en ruine, injouable",
    "restauration": "en restauration",
}
MECANISMES = {
    "mecanique": "mécanique",
    "mecanique_suspendue": "mécanique suspendue",
    "mecanique_balanciers": "mécanique à balanciers",
    "mecanique_barker": "mécanique Barker",
    "numerique": "numérique",
    "electrique": "électrique",
    "electrique_proportionnelle": "électrique proportionnelle",
    "electro_pneumatique": "électro-pneumatique",
}
PROPRIETAIRES = {
    "interco": "intercommunalité",
    "etat": "État",
    "diocese": "diocèse",
    "congregation": "congrégation",
    "etablissement_scolaire": "établissement scolaire",
    "hopital": "hôpital",
}
EVENEMENTS = {
    "reparation": "réparation",
    "deplacement": "déplacement",
    "demontage": "démontage et stockage",
    "degats": "dégâts",
    "classement_mh": "classement au titre des monuments historiques",
    "inscription_mh": "inscription au titre des monuments historiques",
    "depoussierage": "dépoussiérage",
}
REGISTRES = {"basse": "basse", "dessus": "dessus", "basse_et_dessus": "basse et dessus séparés"}


class Injoignable(Exception):
    """Site en panne, fiche absente ou réponse inattendue."""


class SansRedirection(HTTPRedirectHandler):
    """Le serveur ne va que sur l'Inventaire, jamais là où une réponse l'enverrait."""

    def redirect_request(self, *args):
        return None


ouvrir = build_opener(SansRedirection).open


def importer(adresse):
    """Champs d'un orgue, tirés de sa fiche. Un champ dont la fiche ne dit rien est vide."""
    fiche = re.search(r"/detail/([\w-]+)", adresse, re.ASCII)
    try:
        requete = Request(ADRESSE % fiche[1], headers={"User-Agent": "liturgical-music-planner"})
        with ouvrir(requete, timeout=10) as reponse:
            donnees = json.loads(reponse.read(TAILLE_MAX))
        textes = {
            "composition": composition(donnees),
            "caracteristiques": caracteristiques(donnees),
            "historique": historique(donnees),
        }
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as erreur:
        raise Injoignable from erreur
    return {nom: valeur[:LONGUEUR_MAX] for nom, valeur in textes.items()}


def texte(valeur):
    """Texte simple : les descriptions de l'Inventaire sont en HTML."""
    valeur = re.sub(r"(?i)<br\s*/?>|</(p|li|div|h\d)>", "\n", re.sub("[\0\u200b\ufeff]", "", str(valeur or "")))
    lignes = (" ".join(ligne.split()) for ligne in unescape(strip_tags(valeur)).splitlines())
    return "\n".join(ligne for ligne in lignes if ligne)


def choix(noms, cle):
    cle = texte(cle)
    return noms.get(cle, cle.replace("_", " "))


def parentheses(*valeurs):
    valeurs = [v for v in map(texte, valeurs) if v]
    return f" ({', '.join(valeurs)})" if valeurs else ""


def composition(donnees):
    claviers = []
    for c in donnees["claviers"]:
        lignes = [(texte(c["type"]) or "Clavier") + parentheses(c["etendue"], c["is_expressif"] and "expressif", c["commentaire"])]
        for j in c["jeux"]:
            nom = f"{texte(j['type']['nom'])} {texte(j['type']['hauteur'])}".strip()
            lignes.append(nom + parentheses(choix(REGISTRES, j["configuration"]), j["commentaire"]))
        claviers.append("\n".join(lignes))
    if donnees["accessoires"]:
        claviers.append("Accessoires : " + ", ".join(map(texte, donnees["accessoires"])))
    return "\n\n".join(claviers)


def lire_composition(valeur):
    """Claviers et accessoires du texte écrit par `composition`, même corrigé à la main. Rien si aucun jeu n'y est listé."""
    claviers, accessoires = [], []
    for bloc in re.split(r"\n\s*\n", valeur.replace("\r", "").strip()):
        if not bloc:
            continue
        if bloc.lower().startswith("accessoires"):
            liste = re.sub(r"(?i)^accessoires\s*:?", "", bloc)
            accessoires += [a.strip() for a in re.split(r"\n|,(?![^()]*\))", liste) if a.strip()]
            continue
        titre, *jeux = [" ".join(ligne.split()) for ligne in bloc.splitlines()]
        nom, detail = separer(titre)
        detail, _virgule, numero = detail.rpartition(", ") if re.search(r"(^|, )[IVX]+$", detail) else (detail, "", "")
        claviers.append({"numero": numero, "nom": nom, "detail": detail, "jeux": [jeu(ligne) for ligne in jeux]})
    return (claviers, accessoires) if any(c["jeux"] for c in claviers) else ([], [])


def separer(ligne):
    """« Nom (remarque) » en deux."""
    nom, _parenthese, remarque = ligne.partition(" (")
    return (nom, remarque[:-1]) if remarque.endswith(")") else (ligne, "")


def jeu(ligne):
    """Nom, hauteur en pieds ou nombre de rangs, remarque."""
    nom, remarque = separer(ligne)
    hauteur = re.search(r" ((\d+ )?\d+(/\d+)?['’]?|[IVX]+(-[IVX]+)?)$", nom)
    return (nom[: hauteur.start()], hauteur[1], remarque) if hauteur else (nom, "", remarque)


def caracteristiques(donnees):
    d = donnees
    courts = [
        ("Emplacement", texte(d["emplacement"])),
        ("État", choix(ETATS, d["etat"])),
        ("Propriétaire", choix(PROPRIETAIRES, d["proprietaire"])),
        ("Monument historique, référence Palissy", texte(d["references_palissy"])),
        ("Diapason", texte(d["diapason"])),
        ("Tempérament", texte(d["temperament"])),
        ("Transmission des notes", choix(MECANISMES, d["transmission_notes"]) + parentheses(d["transmission_commentaire"])),
        ("Tirage des jeux", choix(MECANISMES, d["tirage_jeux"]) + parentheses(d["tirage_commentaire"])),
    ]
    longs = [
        ("Buffet", d["buffet"]),
        ("Console", d["console"]),
        ("Sommiers", d["sommiers"]),
        ("Soufflerie", d["soufflerie"]),
        ("Tuyauterie", d["commentaire_tuyauterie"]),
    ]
    blocs = [texte(d["resume"]), "\n".join(f"{nom} : {valeur.strip()}" for nom, valeur in courts if valeur)]
    blocs += [f"{nom} : {valeur}" for nom, valeur in ((nom, texte(valeur)) for nom, valeur in longs) if valeur]
    return "\n\n".join(bloc for bloc in blocs if bloc)


def historique(donnees):
    """Les constructeurs n'y sont que cités : le champ « facteur » est celui qui entretient l'orgue."""
    blocs = []
    for e in sorted(donnees["evenements"], key=lambda e: e["annee"] or 0):
        annees = " – ".join(dict.fromkeys(str(a) for a in (e["annee"], e["annee_fin"]) if a))
        titre = f"{'vers ' if e['circa'] else ''}{annees} : {choix(EVENEMENTS, e['type'])}{parentheses(*e['facteurs'])}"
        blocs.append("\n".join(filter(None, [titre, texte(e["resume"])])))
    sources = [" ".join(filter(None, [texte(s["description"]), texte(s["lien"])])) for s in donnees["sources"]]
    if any(sources):
        blocs.append("Sources :\n" + "\n".join(filter(None, sources)))
    return "\n\n".join(blocs)
