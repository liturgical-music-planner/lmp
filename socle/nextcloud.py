"""Raccordement à Nextcloud (« Login Flow v2 ») : l'administrateur se connecte chez Nextcloud, l'application reçoit un mot de passe d'application.

Interface : `demander()` puis `recevoir()`, `raccorder()`, et `revoquer()`. Les échecs lèvent `ErreurSauvegarde`, sans jeton ni mot de passe dans le message.
"""

import base64
import http.client
import json
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from urllib.parse import quote, unquote, urlencode, urlsplit

from django.utils.translation import gettext as _

from . import sauvegarde
from .chiffrement import chiffrer, dechiffrer
from .models import EmplacementSauvegarde
from .sauvegarde import ErreurSauvegarde

CLIENT = "Musique liturgique"  # nom du mot de passe d'application dans Nextcloud
DELAI = 15
DUREE = 20 * 60  # validité du jeton, fixée par Nextcloud
FICHIERS = "/remote.php/dav/files/"


@contextmanager
def _erreurs():
    try:
        yield
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            raise ErreurSauvegarde(_("cette adresse renvoie vers une autre : donnez celle affichée par le navigateur quand Nextcloud est ouvert")) from e
        if e.code in (404, 405):
            raise ErreurSauvegarde(_("aucun Nextcloud ne répond à cette adresse : donnez seulement le début, sans la page ouverte")) from e
        raise ErreurSauvegarde(sauvegarde._injoignable(e)) from e
    except (OSError, http.client.HTTPException) as e:
        raise ErreurSauvegarde(sauvegarde._injoignable(e)) from e
    except (ValueError, KeyError, TypeError):  # sans la cause : elle pourrait citer la réponse
        raise ErreurSauvegarde(_("la réponse n'est pas celle d'un Nextcloud : vérifiez l'adresse")) from None


def _appel(methode, url, donnees=None, acces=None):
    entetes = {"User-Agent": CLIENT, "Accept": "application/json", "OCS-APIRequest": "true"}
    if acces:
        entetes["Authorization"] = "Basic " + base64.b64encode(":".join(acces).encode()).decode()
    corps = None if donnees is None else urlencode(donnees).encode()
    demande = urllib.request.Request(url, data=corps, headers=entetes, method=methode)
    with urllib.request.build_opener(sauvegarde._SansRedirection).open(demande, timeout=DELAI) as reponse:
        return reponse.read(100_000)


def _origine(url):
    parties = urlsplit(url)
    return parties.scheme, parties.hostname, parties.port or 443


def _meme_serveur(adresse, url):
    """`url`, annoncée par Nextcloud, si elle est en https sur le serveur choisi : sinon le mot de passe partirait ailleurs."""
    url = str(url)
    if _origine(url) != _origine(adresse) or "@" in urlsplit(url).netloc:
        annonce = "{}://{}".format(*_origine(url)[:2])
        raise ErreurSauvegarde(_("Nextcloud annonce une autre adresse que celle saisie (%s) : saisissez celle-là si elle est en https et vous appartient, sinon corrigez la configuration de Nextcloud") % annonce)
    return url


def racine(url):
    """Adresse de Nextcloud, sous-dossier compris, à partir de celle saisie ou de celle du dossier enregistré."""
    with _erreurs():
        parties = urlsplit(url)
        if parties.scheme != "https" or not parties.hostname or "@" in parties.netloc:
            raise ErreurSauvegarde(_("l'adresse doit commencer par https://, sans identifiant dedans"))
        _origine(url)  # port invalide
    chemin = parties.path.partition(FICHIERS)[0].partition("/index.php")[0]
    return f"https://{parties.netloc}{chemin.rstrip('/')}"


def demander(url):
    """Ouvre une demande de connexion. À garder côté serveur ; seule `connexion` (la page de Nextcloud) se montre."""
    adresse = racine(url)
    with _erreurs():
        reponse = json.loads(_appel("POST", quote(adresse, safe=":/%[]") + "/index.php/login/v2", {}))
        return {
            "adresse": adresse,
            "connexion": _meme_serveur(adresse, reponse["login"]),
            "attente": _meme_serveur(adresse, reponse["poll"]["endpoint"]),
            "jeton": chiffrer(str(reponse["poll"]["token"])),
            "heure": time.time(),
        }


def recevoir(demande):
    """L'emplacement avec son accès, pas encore vérifié ni enregistré ; None tant que la connexion n'est pas autorisée."""
    with _erreurs():
        try:
            reponse = json.loads(_appel("POST", demande["attente"], {"token": dechiffrer(demande["jeton"]) or ""}))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
        # L'adresse saisie d'abord : celle annoncée reste à contrôler, et ce mot de passe doit pouvoir être révoqué.
        emplacement = EmplacementSauvegarde(mode="nextcloud", url=demande["adresse"], identifiant=str(reponse["loginName"]))
        emplacement.definir_mot_de_passe(str(reponse["appPassword"]))
        emplacement.serveur = reponse.get("server")
        return emplacement


def separer(url):
    """Adresse d'un dossier enregistré : (adresse des fichiers du compte, dossier lisible)."""
    debut, fichiers, reste = url.partition(FICHIERS)
    compte, _barre, dossier = reste.partition("/")
    return debut + fichiers + compte, unquote(dossier)


def raccorder(emplacement, dossier):
    """Trouve le compte, y crée le dossier et y fait l'essai. Vrai s'il est déjà utilisé (`sauvegarde.occupe`). En cas d'échec, l'accès reçu est révoqué : rien ne reste chez Nextcloud."""
    try:
        with _erreurs():
            serveur = racine(_meme_serveur(emplacement.url, emplacement.serveur))
            acces = emplacement.identifiant, dechiffrer(emplacement.mot_de_passe)
            compte = json.loads(_appel("GET", quote(serveur, safe=":/%[]") + "/ocs/v1.php/cloud/user?format=json", acces=acces))["ocs"]["data"]["id"]
            if not compte or not isinstance(compte, str):
                raise ValueError
            url = f"{serveur}{FICHIERS}{quote(compte, safe='')}/{quote(dossier)}"
            if len(url) > 500 or len(emplacement.identifiant) > 200:  # tailles des colonnes
                raise ValueError
        essai = EmplacementSauvegarde(mode="nextcloud", url=url, identifiant=emplacement.identifiant, mot_de_passe=emplacement.mot_de_passe)
        sauvegarde.verifier_destination(essai)
        occupe = sauvegarde.occupe(essai)
    except ErreurSauvegarde as e:
        if not revoquer(emplacement):
            raise ErreurSauvegarde(f"{e}. {avis_revocation()}") from e
        raise
    emplacement.url = url
    return occupe


def revoquer(emplacement):
    """Retire le mot de passe d'application chez Nextcloud. Faux si ce n'est pas fait : à dire à l'administrateur (`avis_revocation`)."""
    secret = dechiffrer(emplacement.mot_de_passe)
    if secret is None:
        return False
    try:
        with _erreurs():
            _appel("DELETE", quote(racine(emplacement.url), safe=":/%[]") + "/ocs/v2.php/core/apppassword", acces=(emplacement.identifiant, secret))
    except ErreurSauvegarde as e:
        return getattr(e.__cause__, "code", None) == 401  # déjà révoqué depuis Nextcloud
    return True


def retrait():
    return _("retirez « %s » dans Nextcloud, Paramètres personnels › Sécurité") % CLIENT


def avis_revocation():
    return _("L'accès donné à l'application n'a pas pu être révoqué : retirez « %s » vous-même dans Nextcloud, Paramètres personnels › Sécurité.") % CLIENT
