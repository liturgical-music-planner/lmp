"""Textes liturgiques d'AELF, lus à la demande sur son API et jamais enregistrés : ni base, ni cache, ni fichier.

Seules les références des lectures (« Lc 2, 1-14 ») le sont, par `repertoire.programme`.

L'API n'a ni documentation ni garantie : tout ce qui dépend de son format est ici.
"""

import json
import re
from datetime import timedelta
from html import escape, unescape
from html.parser import HTMLParser
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from django.conf import settings
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe
from django.utils.timezone import localtime
from django.utils.translation import gettext as _

from socle.langues import langue_commune
from socle.models import Instance
from socle.sauvegarde import _SansRedirection

from .liturgie import ANTICIPEE, anticipable, anticipee_par_defaut, calendrier, choix, paques, premieres_vepres
from .models import TypeOffice
from .noms import simple

ADRESSE = "https://api.aelf.org/v1/%s/%s/%s"
DELAI = 10  # secondes
TAILLE_MAX = 1024 * 1024  # les plus longues réponses font moins de 100 Ko

MESSE = TypeOffice.OfficeAelf.MESSE
SOIR = 16  # heure à partir de laquelle une messe peut être celle du lendemain

# Les messes d'AELF n'ont pas d'identifiant, seulement un nom, à la casse et aux accents variables.
MESSES = {
    "veille": r"veille au soir",
    "nuit": r"\bnuit\b",
    "aurore": r"\baurore\b",
    "veillee": r"veillee pascale",
    "chrismale": r"chrismale",
    "cene": r"\bcene\b",
    "procession": r"^procession",
    "jour": r"^messe du jour",
}

ouvrir = build_opener(_SansRedirection).open


class Injoignable(Exception):
    """AELF en panne, trop lent, ou réponse inattendue."""


class Absent(Injoignable):
    """AELF n'a rien pour cette date : il publie environ dix mois à l'avance."""


class Coupe(Injoignable):
    """Démonstration ou tests : AELF n'est jamais interrogé."""


def lire(point, jour, zone):
    """Réponse de l'API : `point` est une valeur d'`OfficeAelf`, ou « informations »."""
    if settings.DEMO or settings.AELF_COUPE:
        raise Coupe
    requete = Request(ADRESSE % (point, jour.isoformat(), zone), headers={"User-Agent": "liturgical-music-planner"})
    limite, corps = monotonic() + DELAI, b""
    try:
        with ouvrir(requete, timeout=DELAI) as reponse:
            while bloc := reponse.read1(65536):
                corps += bloc
                if len(corps) > TAILLE_MAX or monotonic() > limite:
                    raise Injoignable
        donnees = json.loads(corps)
    except HTTPError as erreur:
        erreur.close()
        raise (Absent if erreur.code == 404 else Injoignable) from erreur
    except (OSError, HTTPException, ValueError, RecursionError) as erreur:  # une page HTML n'est pas du JSON
        raise Injoignable from erreur
    if not isinstance(donnees, dict):
        raise Injoignable
    return donnees


class Nettoyeur(HTMLParser):
    """Garde quelques balises, sans aucun attribut, et les referme toutes."""

    PERMISES = {"p", "strong", "b", "em", "i", "u", "sup"}
    MUETTES = {"script", "style"}

    def __init__(self):
        super().__init__()
        self.sortie, self.ouvertes, self.muette = [], [], ""

    def handle_starttag(self, balise, attributs):
        if balise in self.MUETTES:
            self.muette = balise
        elif balise == "br":
            self.sortie.append("<br>")
        elif balise == "span":  # numéro de verset, ou rien
            self.ouvrir(balise, "sup" if ("class", "verse_number") in attributs else "")
        elif balise in self.PERMISES:
            self.ouvrir(balise, balise)

    def ouvrir(self, balise, rendue):
        self.ouvertes.append((balise, rendue))
        self.sortie.append(rendue and f"<{rendue}>")

    def fermer(self):
        rendue = self.ouvertes.pop()[1]
        self.sortie.append(rendue and f"</{rendue}>")

    def handle_endtag(self, balise):
        if balise == self.muette:
            self.muette = ""
        elif any(balise == b for b, _rendue in self.ouvertes):
            while self.ouvertes[-1][0] != balise:
                self.fermer()
            self.fermer()

    def handle_data(self, texte):
        if not self.muette:
            self.sortie.append(escape(texte))


def nettoyer(html):
    """HTML d'AELF réduit à la mise en forme utile, sûr à afficher."""
    if not isinstance(html, str):
        return ""
    nettoyeur = Nettoyeur()
    nettoyeur.feed(html)
    nettoyeur.close()
    while nettoyeur.ouvertes:
        nettoyeur.fermer()
    return mark_safe("".join(nettoyeur.sortie).strip())


def texte(valeur):
    """Texte simple, échappé ensuite par le gabarit."""
    return " ".join(unescape(strip_tags(valeur)).split()) if isinstance(valeur, str) else ""


def titre_lecture(genre):
    if m := re.fullmatch(r"lecture_(\d+)", genre):
        return _("1re lecture") if m[1] == "1" else _("%se lecture") % m[1]
    titres = {
        "psaume": _("Psaume"),
        "cantique": _("Cantique"),
        "sequence": _("Séquence"),
        "epitre": _("Épître"),
        "evangile": _("Évangile"),
        "entree_messianique": _("Entrée messianique"),
    }
    return titres.get(genre) or genre.replace("_", " ").capitalize()


def sections_messe(messe):
    sections, avant = [], None
    for x in messe["lectures"]:
        genre = texte(x.get("type"))
        titre = titre_lecture(genre)
        sections.append({
            # Le même genre deux fois de suite : forme brève, ou lecture au choix.
            "titre": _("%s, au choix") % titre if genre == avant else titre,
            "reference": texte(x.get("ref")),
            "sous_titre": texte(x.get("titre")),
            "refrain": nettoyer(x.get("refrain_psalmique")),
            "verset": nettoyer(x.get("verset_evangile")),
            "intro": texte(x.get("intro_lue")),
            "texte": nettoyer(x.get("contenu")),
        })
        avant = genre
    return sections


def titre_partie(cle):
    titres = {
        "introduction": _("Introduction"),
        "hymne": _("Hymne"),
        "antienne": _("Antienne"),
        "antienne_invitatoire": _("Antienne de l'invitatoire"),
        "psaume": _("Psaume"),
        "psaume_invitatoire": _("Psaume de l'invitatoire"),
        "pericope": _("Parole de Dieu"),
        "repons": _("Répons"),
        "repons_lecture": _("Répons"),
        "repons_patristique": _("Répons"),
        "verset_psaume": _("Verset"),
        "lecture": _("Lecture"),
        "texte_patristique": _("Lecture patristique"),
        "te_deum": _("Te Deum"),
        "antienne_zacharie": _("Antienne"),
        "antienne_magnificat": _("Antienne"),
        "antienne_symeon": _("Antienne"),
        "cantique_zacharie": _("Cantique de Zacharie"),
        "cantique_mariale": _("Cantique de Marie"),
        "cantique_symeon": _("Cantique de Syméon"),
        "intercession": _("Intercession"),
        "notre_pere": _("Notre Père"),
        "oraison": _("Oraison"),
        "benediction": _("Bénédiction"),
        "hymne_mariale": _("Hymne mariale"),
    }
    cle = re.sub(r"_\d+$", "", cle)
    return titres.get(cle) or cle.replace("_", " ").capitalize()


def sections_heure(heure):
    """Laudes, vêpres… : les parties, dans l'ordre d'AELF."""
    sections = []
    for cle, valeur in heure.items():
        if cle == "titre_patristique":  # repris avec le texte qui le suit
            continue
        partie = valeur if isinstance(valeur, dict) else {"texte": valeur}
        titre, reference = titre_partie(cle), texte(partie.get("reference"))
        cantique = cle.startswith("psaume") and reference and not reference[0].isdigit()
        if cantique:  # « CANTIQUE (Ph 2) »
            titre, reference = reference.replace("CANTIQUE", _("Cantique")), ""
        sous_titre = texte(heure.get("titre_patristique") if cle == "texte_patristique" else partie.get("titre"))
        contenu = nettoyer(partie.get("texte"))
        if contenu or sous_titre:
            sections.append({
                "titre": titre,
                "reference": reference,
                "cantique": cantique,
                "sous_titre": "" if sous_titre == titre else sous_titre,
                "texte": "" if contenu == titre else contenu,
                "auteur": ", ".join(filter(None, [texte(partie.get("auteur")), texte(partie.get("editeur"))])),
            })
    return sections


def jour_deduit(heure, cle, j, demain):
    """Date dont on prend les lectures. None : la personne choisit."""
    veille_de_noel = (j.date.month, j.date.day) == (12, 24)
    veille_de_paques = demain.date == paques(demain.date.year)
    if cle == ANTICIPEE or veille_de_paques or (cle == "nuit" and veille_de_noel):
        return demain.date
    if cle or heure < SOIR or not anticipable(j, demain):
        return j.date
    if anticipee_par_defaut(j, demain):
        return demain.date
    # Un samedi soir de solennité, la messe peut être celle du jour ou celle du dimanche.
    return None if demain.date.weekday() == 6 else j.date


def messe_deduite(heure, cle, j, demain, date):
    """Clé de `MESSES` attendue à cette date. None : la personne choisit, s'il y en a plusieurs."""
    paques_ = paques(date.year)
    if date == demain.date:
        if date == paques_:
            return "veillee"
        if (date.month, date.day) == (12, 25) and cle != ANTICIPEE:
            return "nuit" if cle == "nuit" or heure >= 22 else None
        return "veille"
    if cle in MESSES:
        return cle
    if cle:
        return "jour"
    if date == paques_ and heure < 6:
        return "veillee"
    if date == paques_ - timedelta(days=3):
        return "cene" if heure >= SOIR else "chrismale"
    if (date.month, date.day) == (12, 25) and heure < 8:
        return "nuit" if heure < 5 else "aurore"
    return "jour"


def choisir(noms, voulue):
    """Rang, parmi ces noms de messes, de celle qu'on attend. None : aucune ne s'impose."""
    if len(noms) == 1:
        return 0
    noms = [simple(nom) for nom in noms]
    for cle in [voulue, "jour"] if voulue == "veille" else [voulue] if voulue else []:
        trouvees = [i for i, nom in enumerate(noms) if re.search(MESSES[cle], nom)]
        if len(trouvees) == 1:
            return trouvees[0]
    if voulue in ("veille", "jour"):  # Rameaux : « Messe de la Passion », à côté de la procession
        autres = [i for i, nom in enumerate(noms) if not any(re.search(m, nom) for m in MESSES.values())]
        if len(autres) == 1:
            return autres[0]
    return None


def references(contexte):
    """Références seules des lectures d'une `page`, une par ligne : jamais un titre, un refrain ou un texte."""
    lignes = []
    for s in contexte.get("sections") or []:
        if s["reference"]:
            lignes.append(_("%(lecture)s : %(reference)s") % {"lecture": s["titre"], "reference": s["reference"]})
        elif s.get("cantique"):  # sa référence est dans son titre
            lignes.append(s["titre"])
    return "\n".join(lignes)


@langue_commune()
def references_deduites(office):
    """Dans la langue de l'instance, car enregistrées pour tous. "" sans réponse, ou si le jour ou la messe reste à choisir."""
    return references(page(office))


def page(office, jour_choisi="", messe_choisie=""):
    """Contexte de la page « Lectures » d'un office : textes, et choix du jour et de la messe."""
    point = office.type.office_aelf
    debut = localtime(office.debut)
    jour, lendemain = debut.date(), debut.date() + timedelta(days=1)
    liturgie = calendrier(jour, lendemain + timedelta(days=1))
    j, demain = liturgie[jour], liturgie[lendemain]
    cle = office.celebration if office.celebration in choix(j, demain) else ""

    jours = {jour.isoformat(): j}
    if anticipable(j, demain) or lendemain == paques(lendemain.year):
        jours[lendemain.isoformat()] = demain
    # AELF donne les premières vêpres à la date de la veille : une heure se lit à sa propre date.
    date = jours[jour_choisi].date if jour_choisi in jours else jour_deduit(debut.hour, cle, j, demain) if point == MESSE else jour
    contexte = {"jours": jours if len(jours) > 1 else None, "date": date and date.isoformat()}
    if not date:
        return contexte
    try:
        donnees = lire(point, date, Instance.objects.get().zone_aelf)
        informations = donnees.get("informations") or {}
        contexte["jour"] = list(dict.fromkeys(filter(None, (texte(informations.get(f"ligne{n}")) for n in (1, 2, 3)))))
        if point == TypeOffice.OfficeAelf.VEPRES and premieres_vepres(liturgie[date], suivant := liturgie[date + timedelta(days=1)]):
            contexte["jour"] = [_("Premières vêpres : %s") % suivant.nom]  # AELF garde l'en-tête du jour même
        if point != MESSE:
            return contexte | {"sections": sections_heure(donnees[point])}
        messes = [m for m in donnees["messes"] if m["lectures"]]  # sans lecture : un simple renvoi à un autre jour
        noms = [texte(m["nom"]) for m in messes]
        if messe_choisie in map(str, range(len(messes))):
            rang = int(messe_choisie)
        else:
            rang = choisir(noms, messe_deduite(debut.hour, cle, j, demain, date))
        return contexte | {
            "messes": noms if len(noms) > 1 else None,
            "rang": rang,
            "nom": noms[rang] if rang is not None else "",
            "sections": sections_messe(messes[rang]) if rang is not None else [],
        }
    except Coupe:
        erreur = _("Les lectures ne sont pas affichées sur ce site de démonstration.")
    except Absent:
        erreur = _("AELF n'a pas de textes pour cette date. Il les publie environ dix mois à l'avance.")
    except (Injoignable, KeyError, TypeError, AttributeError):
        erreur = _("AELF ne répond pas comme prévu. Réessayez dans quelques minutes.")
    return contexte | {"erreur": erreur}
