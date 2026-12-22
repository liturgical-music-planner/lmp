"""Destination « Dropbox », dans le dossier réservé à l'application Dropbox créée par l'administrateur (« App folder »).

Raccordement (OAuth avec PKCE, sans clé secrète ni adresse de retour) : `demander()` puis `recevoir()` avec le code affiché par Dropbox, `raccorder()`, et `revoquer()`.
L'emplacement garde la clé d'application dans `identifiant` et le jeton de renouvellement, chiffré, dans `mot_de_passe`.
Les échecs lèvent `ErreurSauvegarde` et ne citent que le code d'erreur de Dropbox.
"""

import base64
import hashlib
import http.client
import json
import re
import secrets
import shutil
import time
import urllib.error
import urllib.request
from contextlib import suppress
from urllib.parse import quote, unquote, urlencode

from django.utils.translation import gettext as _

from . import sauvegarde
from .chiffrement import chiffrer, dechiffrer
from .models import EmplacementSauvegarde
from .sauvegarde import BLOC, ErreurSauvegarde

API = "https://api.dropboxapi.com"
CONTENU = "https://content.dropboxapi.com"
MORCEAU = 16 * BLOC  # un seul en mémoire à la fois ; Dropbox en accepte 150 au plus
DELAI = 60
DELAI_ASSEMBLAGE = 300  # Dropbox réunit les morceaux avant de répondre
DUREE = 20 * 60  # validité de la demande, de notre côté
PORTEES = ("files.metadata.read", "files.content.read", "files.content.write")  # lister, restaurer, envoyer et effacer


class AccesRetire(ErreurSauvegarde):
    """Dropbox ne reconnaît plus le jeton."""


def _refus(e):
    """L'erreur à lever pour une réponse d'échec, d'après son code Dropbox ; à défaut, d'après son code HTTP."""
    code = ""
    with e, suppress(OSError, http.client.HTTPException, ValueError, AttributeError):
        corps = json.loads(e.read(100_000))
        code = re.match("[a-z_/]{0,80}", str(corps.get("error_summary") or corps.get("error")))[0].strip("/")
    detail = f" (HTTP {e.code}{f', {code}' if code else ''})"
    if code.startswith(("invalid_grant", "invalid_access_token", "expired_access_token")):
        return AccesRetire(_("l'accès à Dropbox a été retiré : dans Réglages › Sauvegardes, modifiez l'emplacement Dropbox et cochez « Me connecter de nouveau à Dropbox »") + detail)
    introuvable = _("le dossier ou la sauvegarde n'est plus dans Dropbox : remettez-le en place sur dropbox.com, ou lancez une nouvelle sauvegarde")
    nom = _("Dropbox refuse ce nom de dossier : choisissez-en un autre dans Réglages › Sauvegardes")
    for motif, texte in (
        ("missing_scope", _("il manque des autorisations à votre application Dropbox : cochez-les dans son onglet « Permissions » (voir la documentation), puis connectez-vous de nouveau dans Réglages › Sauvegardes")),
        ("client", _("Dropbox refuse votre application : vérifiez la clé d'application dans Réglages › Sauvegardes et, dans l'onglet « Settings » de l'application sur Dropbox, que « Allow public clients » est réglé sur « Allow »")),
        ("insufficient_space", _("il n'y a plus de place dans Dropbox : libérez-en, puis réessayez")),
        ("path/not_found", introuvable),
        ("path_lookup/not_found", introuvable),
        ("disallowed_name", nom),
        ("malformed_path", nom),
    ):
        if motif in code:
            return ErreurSauvegarde(texte + detail)
    if e.code == 403:
        return ErreurSauvegarde(_("Dropbox refuse cette opération à ce compte : vérifiez son offre et ses droits sur dropbox.com") + detail)
    return ErreurSauvegarde(_("Dropbox a répondu par une erreur : réessayez plus tard") + detail)


def _ouvrir(url, donnees, entetes, delai=DELAI):
    demande = urllib.request.Request(url, data=donnees, headers=entetes, method="POST")
    try:
        return urllib.request.build_opener(sauvegarde._SansRedirection).open(demande, timeout=delai)
    except urllib.error.HTTPError as e:
        raise _refus(e) from e
    except (OSError, http.client.HTTPException) as e:
        raise ErreurSauvegarde(_("Dropbox est injoignable : vérifiez que ce serveur a accès à Internet, puis réessayez (%s)") % str(getattr(e, "reason", e))[:200]) from e


def _lire(reponse, *champs):
    """Valeurs de ces champs dans une réponse JSON."""
    try:
        with reponse:
            contenu = json.loads(reponse.read())
        return [contenu[c] for c in champs]
    except (ValueError, KeyError, TypeError):  # sans la cause : elle pourrait citer la réponse
        raise ErreurSauvegarde(_("la réponse de Dropbox est incompréhensible : réessayez plus tard")) from None


def _jetons(champs, *voulus):
    return _lire(_ouvrir(f"{API}/oauth2/token", urlencode(champs).encode(), {"Content-Type": "application/x-www-form-urlencoded"}), *voulus)


def separer(url):
    """Adresse d'un dossier enregistré : (application et compte, dossier lisible). Un repère propre au dossier, pas une page à ouvrir."""
    morceaux = url.split("/", 5)
    return "/".join(morceaux[:5]), unquote("/".join(morceaux[5:]))


class Dropbox:
    def __init__(self, url, cle, jeton):
        self.dossier = f"/{separer(url)[1]}"
        self.cle, self.jeton, self.acces, self.fin = cle, jeton, "", 0

    def _autorisation(self):
        if time.time() >= self.fin:  # l'accès dure quelques heures : un long envoi peut en demander plusieurs
            self.acces, duree = _jetons({"grant_type": "refresh_token", "refresh_token": self.jeton, "client_id": self.cle}, "access_token", "expires_in")
            self.fin = time.time() + duree - 300
        return f"Bearer {self.acces}"

    def _api(self, route, arguments):
        return _ouvrir(f"{API}/2/{route}", json.dumps(arguments).encode(), {"Authorization": self._autorisation(), "Content-Type": "application/json"})

    def _contenu(self, route, arguments, donnees=b"", delai=DELAI):
        entetes = {"Authorization": self._autorisation(), "Content-Type": "application/octet-stream", "Dropbox-API-Arg": json.dumps(arguments)}
        return _ouvrir(f"{CONTENU}/2/files/{route}", donnees, entetes, delai)

    def noms(self):
        noms, route, arguments = [], "files/list_folder", {"path": self.dossier}
        while True:
            fichiers, curseur, suite = _lire(self._api(route, arguments), "entries", "cursor", "has_more")
            noms += [f["name"] for f in fichiers if f[".tag"] == "file"]
            if not suite:
                return noms
            route, arguments = "files/list_folder/continue", {"cursor": curseur}

    def envoyer(self, chemin, nom):
        """Le fichier n'apparaît qu'une fois reçu en entier ; Dropbox oublie seul un envoi interrompu."""
        with open(chemin, "rb") as source:
            [envoi] = _lire(self._contenu("upload_session/start", {}, source.read(MORCEAU)), "session_id")
            curseur = {"session_id": envoi, "offset": source.tell()}
            while morceau := source.read(MORCEAU):
                self._contenu("upload_session/append_v2", {"cursor": curseur}, morceau).close()
                curseur["offset"] = source.tell()
        fin = {"path": f"{self.dossier}/{nom}", "mode": "overwrite", "mute": True}
        self._contenu("upload_session/finish", {"cursor": curseur, "commit": fin}, delai=DELAI_ASSEMBLAGE).close()

    def recevoir(self, nom, chemin):
        with self._contenu("download", {"path": f"{self.dossier}/{nom}"}) as reponse, open(chemin, "wb") as cible:
            shutil.copyfileobj(reponse, cible, BLOC)

    def supprimer(self, nom):
        self._api("files/delete_v2", {"path": f"{self.dossier}/{nom}"}).close()


def demander(cle):
    """Ouvre une demande de connexion. À garder côté serveur ; seule `connexion` (la page de Dropbox) se montre."""
    preuve = secrets.token_urlsafe(64)
    empreinte = base64.urlsafe_b64encode(hashlib.sha256(preuve.encode()).digest()).decode().rstrip("=")
    return {
        "cle": cle,
        "connexion": "https://www.dropbox.com/oauth2/authorize?" + urlencode({
            "client_id": cle, "response_type": "code", "token_access_type": "offline", "code_challenge": empreinte, "code_challenge_method": "S256",
        }),
        "jeton": chiffrer(preuve),
        "heure": time.time(),
    }


def recevoir(demande):
    """L'emplacement avec son accès, obtenu contre `demande["code"]`, pas encore vérifié ni enregistré."""
    if not demande["code"]:
        raise ErreurSauvegarde(_("collez le code affiché par Dropbox"))
    champs = {"grant_type": "authorization_code", "code": demande["code"], "client_id": demande["cle"], "code_verifier": dechiffrer(demande["jeton"]) or ""}
    with sauvegarde._erreurs():
        try:
            jeton, compte, portees = _jetons(champs, "refresh_token", "account_id", "scope")
        except AccesRetire as e:
            raise ErreurSauvegarde(_("ce code est refusé ou a expiré : ouvrez de nouveau Dropbox, puis copiez le nouveau code en entier")) from e
    emplacement = EmplacementSauvegarde(mode="dropbox", url=f"https://www.dropbox.com/{demande['cle']}/{quote(compte, safe='')}", identifiant=demande["cle"])
    emplacement.definir_mot_de_passe(jeton)
    if manque := set(PORTEES) - set(portees.split()):
        texte = _("il manque des autorisations à votre application Dropbox (%s) : cochez-les dans son onglet « Permissions », cliquez sur « Submit », puis ouvrez de nouveau Dropbox pour obtenir un autre code") % ", ".join(sorted(manque))
        raise ErreurSauvegarde(texte if revoquer(emplacement) else f"{texte}. {avis_revocation()}")
    return emplacement


def raccorder(emplacement, dossier):
    """Fait l'essai dans ce dossier, créé s'il manque. Vrai s'il est déjà utilisé (`sauvegarde.occupe`). En cas d'échec, l'accès reçu est révoqué."""
    emplacement.url += f"/{quote(dossier)}"
    try:
        sauvegarde.verifier_destination(emplacement)
        return sauvegarde.occupe(emplacement)
    except ErreurSauvegarde as e:
        if not revoquer(emplacement):
            raise ErreurSauvegarde(f"{e}. {avis_revocation()}") from e
        raise


def revoquer(emplacement):
    """Fait oublier à Dropbox le jeton de renouvellement. Faux si ce n'est pas fait : à dire à l'administrateur (`avis_revocation`)."""
    try:
        with sauvegarde._erreurs():
            sauvegarde.destination(emplacement)._api("auth/token/revoke", None).close()
    except AccesRetire:  # déjà retiré depuis Dropbox
        return True
    except ErreurSauvegarde:
        return False
    return True


def retrait():
    return _("retirez votre application sur dropbox.com, Paramètres › Applications connectées (si Dropbox reste un emplacement ici, connectez-vous de nouveau ensuite)")


def avis_revocation():
    return _("L'accès donné à l'application n'a pas pu être révoqué : %s.") % retrait()
