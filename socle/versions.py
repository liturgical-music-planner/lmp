"""Version installée et version disponible : les pages publiques de versions sont lues sur GitHub, une fois par jour.

Rien de l'instance n'est envoyé, et rien n'est installé : Réglages › Vue d'ensemble affiche seulement les commandes à copier.
"""

import json
import re
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from django.conf import settings
from django.db.models import Q
from django.utils.timezone import localdate

from .models import Instance, VersionPubliee
from .sauvegarde import _SansRedirection

DEPOT = "liturgical-music-planner/lmp"
API = f"https://api.github.com/repos/{DEPOT}/"
DELAI = 10  # secondes
TAILLE_MAX = 1024 * 1024  # cent versions font environ 450 Ko

# compose.yaml est dans l'image, et la publication exige qu'il porte le numéro de l'étiquette (publication.yml).
_image = re.search(r"/lmp:(\S+)", (settings.BASE_DIR / "compose.yaml").read_text())
ACTUELLE = _image[1] if _image else ""

FINALE = 3
STADES = {"alpha": 0, "beta": 1, "rc": 2, None: FINALE}

ouvrir = build_opener(_SansRedirection).open


class Injoignable(Exception):
    """GitHub en panne, trop lent, ou réponse inattendue."""


def analyser(version):
    """« 0.2.0-alpha.8 » en valeurs comparables ; None si ce n'est pas un numéro de version."""
    m = re.fullmatch(r"([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})(?:-(alpha|beta|rc)(?:\.([0-9]{1,4}))?)?", version)
    return m and (int(m[1]), int(m[2]), int(m[3]), STADES[m[4]], int(m[5] or 0))


def proposable(version):
    """Plus récente que celle installée ; une préversion n'est proposée qu'à une préversion."""
    voulue, actuelle = analyser(version), analyser(ACTUELLE)
    return bool(voulue and actuelle and voulue > actuelle and (voulue[3] == FINALE or actuelle[3] != FINALE))


def lire(chemin, accepte):
    requete = Request(API + chemin, headers={"User-Agent": "liturgical-music-planner", "Accept": accepte})
    limite, corps = monotonic() + DELAI, b""
    try:
        with ouvrir(requete, timeout=DELAI) as reponse:
            while bloc := reponse.read1(65536):
                corps += bloc
                if len(corps) > TAILLE_MAX or monotonic() > limite:
                    raise Injoignable
        return corps.decode()
    except HTTPError as erreur:
        erreur.close()
        raise Injoignable from erreur
    except (OSError, HTTPException, ValueError) as erreur:
        raise Injoignable from erreur


def chercher():
    """(version, nouveautés) de la plus récente à proposer ; deux textes vides s'il n'y en a pas."""
    try:
        # Le champ « prerelease » de GitHub ne sert pas : toutes les versions y sont cochées, seul le numéro compte.
        publiees = [p["tag_name"].removeprefix("v") for p in json.loads(lire("releases?per_page=100", "application/vnd.github+json")) if not p["draft"]]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as erreur:
        raise Injoignable from erreur
    version = max(filter(proposable, publiees), key=analyser, default="")
    return version, nouveautes(lire(f"contents/CHANGELOG.md?ref=v{version}", "application/vnd.github.raw+json")) if version else ""


def nouveautes(changelog):
    """Parties du journal des changements plus récentes que la version installée."""
    parties = re.split(r"^## ", changelog.replace("\0", ""), flags=re.M)[1:]
    actuelle = analyser(ACTUELLE)
    return "\n".join(f"### {p}" for p in parties if (v := analyser(p.split("\n", 1)[0].strip())) and v > actuelle)


def active():
    return not (settings.DEMO or settings.GITHUB_COUPE) and Instance.objects.values_list("verifier_version", flat=True).get()


def verifier():
    """Un seul essai par jour, réussi ou non."""
    if not analyser(ACTUELLE) or not active():
        return
    VersionPubliee.objects.get_or_create(pk=1)
    if not VersionPubliee.objects.filter(Q(essai_le=None) | ~Q(essai_le=localdate())).update(essai_le=localdate()):
        return
    try:
        version, texte = chercher()
    except Injoignable:
        return  # la page le dit : l'essai est plus récent que la dernière lecture
    VersionPubliee.objects.update(lue_le=localdate(), version=version, nouveautes=texte)


def etat():
    """Pour Réglages › Vue d'ensemble, sans appel réseau."""
    suivi = VersionPubliee.objects.first() or VersionPubliee()
    contexte = {"actuelle": ACTUELLE, "active": active(), "suivi": suivi}
    # Relu ici : l'instance a pu être mise à jour depuis la dernière lecture.
    if contexte["active"] and proposable(suivi.version):
        majeure, mineure, *_reste = analyser(suivi.version)
        contexte |= {
            "disponible": suivi.version,
            "page": f"https://github.com/{DEPOT}/releases/tag/v{suivi.version}",
            "documentation": f"https://docs.liturgicalmusicplanner.org/{majeure}.{mineure}/installation/mise-a-jour.html",
        }
    return contexte
