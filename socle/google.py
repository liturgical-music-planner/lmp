"""Destination « Google Drive », avec l'application Google (client OAuth « web ») créée par l'administrateur, limitée aux fichiers qu'elle crée (`drive.file`).

Raccordement (OAuth avec PKCE et retour automatique) : `demander()`, puis au retour `etat_valide()`, `recevoir()`, `raccorder()`, et `revoquer()`.
L'emplacement garde l'ID client dans `identifiant` ; le code secret du client et le jeton de renouvellement, chiffrés, dans `mot_de_passe`.
Les échecs lèvent `ErreurSauvegarde` et ne citent que le code d'erreur de Google.
"""

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import time
import urllib.error
import urllib.request
from contextlib import contextmanager, suppress
from urllib.parse import quote, urlencode, urlsplit

from django.conf import settings
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext as _

from . import sauvegarde
from .chiffrement import chiffrer, dechiffrer
from .dropbox import separer
from .models import EmplacementSauvegarde
from .sauvegarde import BLOC, ErreurSauvegarde

HOTE = "www.googleapis.com"
API = f"https://{HOTE}/drive/v3"
ENVOI = f"https://{HOTE}/upload/drive/v3/files"
OAUTH = "https://oauth2.googleapis.com"
PORTEE = "https://www.googleapis.com/auth/drive.file"  # seulement les fichiers créés par l'application
DOSSIER = "application/vnd.google-apps.folder"
MORCEAU = 16 * BLOC  # un seul en mémoire à la fois ; Google exige un multiple de 256 Kio
DELAI = 60
DELAI_ENVOI = 300  # Google enregistre le fichier avant de répondre au dernier morceau
DUREE = 20 * 60  # validité de la demande, de notre côté


class AccesRetire(ErreurSauvegarde):
    """Google ne reconnaît plus le jeton."""


def _refus(e):
    """L'erreur à lever pour une réponse d'échec, d'après le code donné par Google ; à défaut, d'après son code HTTP."""
    code = ""
    with e, suppress(OSError, http.client.HTTPException, ValueError, AttributeError, LookupError, TypeError):
        erreur = json.loads(e.read(100_000))["error"]
        code = re.match("[A-Za-z_]{0,60}", erreur if isinstance(erreur, str) else erreur["errors"][0]["reason"])[0]
    detail = f" (HTTP {e.code}{f', {code}' if code else ''})"
    reconnecter = _("dans Réglages › Sauvegardes, modifiez l'emplacement Google Drive et cochez « Me connecter de nouveau à Google »")
    if code in ("invalid_grant", "invalid_token", "authError"):
        return AccesRetire(_("l'accès à Google Drive a expiré ou a été retiré : %s. Si cela revient chaque semaine, passez votre application Google « In production » (voir la documentation)") % reconnecter + detail)
    application = _("Google refuse votre application : dans Réglages › Sauvegardes, saisissez de nouveau l'ID client et le code secret affichés par la console Google")
    etablissement = _("l'administrateur Google de votre établissement bloque cet accès : demandez-lui d'autoriser votre application, ou utilisez un autre compte Google")
    texte = {
        "invalid_client": application, "unauthorized_client": application, "deleted_client": application,
        "redirect_uri_mismatch": _("Google ne reconnaît pas l'adresse de retour : dans la console Google, copiez-la dans « Authorized redirect URIs » telle que l'affiche Réglages › Sauvegardes"),
        "accessNotConfigured": _("Google Drive n'est pas activé pour votre application : dans la console Google, ouvrez « Google Drive API », cliquez sur « Enable », attendez quelques minutes, puis réessayez"),
        "storageQuotaExceeded": _("il n'y a plus de place dans Google Drive : libérez-en (corbeille comprise), puis réessayez"),
        "admin_policy_enforced": etablissement, "org_internal": etablissement, "domainPolicy": etablissement,
        "insufficientPermissions": _("il manque une autorisation : %s") % reconnecter,
        "notFound": _("la sauvegarde ou le dossier n'est plus dans Google Drive : lancez une nouvelle sauvegarde"),
    }.get(code, _("Google a répondu par une erreur : réessayez plus tard"))
    return ErreurSauvegarde(texte + detail)


def _ouvrir(methode, url, donnees=None, entetes={}, delai=DELAI):
    demande = urllib.request.Request(url, data=donnees, headers=entetes, method=methode)
    try:
        return urllib.request.build_opener(sauvegarde._SansRedirection).open(demande, timeout=delai)
    except urllib.error.HTTPError as e:
        if e.code == 308 and methode == "PUT":  # « Resume Incomplete » : morceau reçu, la suite est attendue
            return e
        raise _refus(e) from e
    except (OSError, http.client.HTTPException) as e:
        raise ErreurSauvegarde(_("Google est injoignable : vérifiez que ce serveur a accès à Internet, puis réessayez (%s)") % str(getattr(e, "reason", e))[:200]) from e


def _incomprehensible():
    return ErreurSauvegarde(_("la réponse de Google est incompréhensible : réessayez plus tard"))


def _lire(reponse, *champs):
    """Valeurs de ces champs dans une réponse JSON."""
    try:
        with reponse:
            contenu = {"nextPageToken": ""} | json.loads(reponse.read())  # absent de la dernière page
        return [contenu[c] for c in champs]
    except (ValueError, KeyError, TypeError):  # sans la cause : elle pourrait citer la réponse
        raise _incomprehensible() from None


def _oauth(route, **champs):
    return _ouvrir("POST", f"{OAUTH}/{route}", urlencode(champs).encode(), {"Content-Type": "application/x-www-form-urlencoded"})


class Google:
    def __init__(self, url, cle, secret):
        self.dossier = separer(url)[1]
        self.cle, (self.code_secret, self.jeton) = cle, json.loads(secret)
        self.acces, self.fin = "", 0
        self.recents = {}  # envoyés à l'instant : la liste de Google peut tarder à les montrer
        self.identifiant_dossier = None

    def _demande(self, methode, url, corps=None, delai=DELAI, **entetes):
        if time.time() >= self.fin:  # l'accès dure une heure : un long envoi peut en demander plusieurs
            self.acces, duree = _lire(_oauth("token", grant_type="refresh_token", refresh_token=self.jeton, client_id=self.cle, client_secret=self.code_secret), "access_token", "expires_in")
            self.fin = time.time() + duree - 300
        if isinstance(corps, dict):
            corps, entetes = json.dumps(corps).encode(), entetes | {"Content-Type": "application/json; charset=UTF-8"}
        return _ouvrir(methode, url, corps, {"Authorization": f"Bearer {self.acces}"} | entetes, delai)

    def _api(self, methode, route, corps=None, **parametres):
        return self._demande(methode, f"{API}/{route}?{urlencode(parametres)}", corps)

    def _chercher(self, filtre):
        """Fichiers non supprimés répondant au filtre, le plus ancien en premier."""
        trouves, suite = [], {}
        while True:
            fichiers, page = _lire(self._api("GET", "files", q=f"{filtre} and trashed = false", fields="nextPageToken,files(id,name)", orderBy="createdTime", pageSize=1000, **suite), "files", "nextPageToken")
            trouves += fichiers
            if not page:
                return trouves
            suite = {"pageToken": page}

    def _trouver_dossier(self, chemin):
        """Le dossier porte une marque, propre à notre application Google : ni un homonyme ni un dossier renommé ne trompent."""
        marque = hashlib.sha256(chemin.encode()).hexdigest()
        dossiers = self._chercher(f"mimeType = '{DOSSIER}' and appProperties has {{ key='lmp' and value='{marque}' }}")
        return marque, dossiers[0]["id"] if dossiers else None

    def _creer_dossier(self, chemin):
        marque, trouve = self._trouver_dossier(chemin)
        if trouve:
            return trouve
        dessus, _barre, nom = chemin.rpartition("/")
        corps = {"name": nom, "mimeType": DOSSIER, "appProperties": {"lmp": marque}}
        if dessus:
            corps["parents"] = [self._creer_dossier(dessus)]
        return _lire(self._api("POST", "files", corps, fields="id"), "id")[0]

    def _fichiers(self):
        self.identifiant_dossier = self.identifiant_dossier or self._trouver_dossier(self.dossier)[1]
        if not self.identifiant_dossier:  # rien d'envoyé, ou dossier supprimé : le prochain envoi le crée
            return []
        return self._chercher(f"'{self.identifiant_dossier}' in parents and mimeType != '{DOSSIER}'")

    def noms(self):
        return [f["name"] for f in self._fichiers()]

    def envoyer(self, chemin, nom):
        """Le fichier n'apparaît qu'une fois reçu en entier ; Google oublie seul un envoi interrompu."""
        self.identifiant_dossier = self.identifiant_dossier or self._creer_dossier(self.dossier)
        taille = os.path.getsize(chemin)
        with self._demande("POST", f"{ENVOI}?uploadType=resumable&fields=id", {"name": nom, "parents": [self.identifiant_dossier]}, **{"X-Upload-Content-Length": str(taille)}) as reponse:
            adresse = reponse.headers.get("Location") or ""
        parties = urlsplit(adresse)
        if (parties.scheme, parties.netloc) != ("https", HOTE):  # l'accès et la sauvegarde ne partent pas ailleurs
            raise _incomprehensible()
        debut = 0
        with open(chemin, "rb") as source:
            while True:
                source.seek(debut)
                morceau = source.read(MORCEAU)
                plage = f"{debut}-{debut + len(morceau) - 1}" if morceau else "*"
                reponse = self._demande("PUT", adresse, morceau, DELAI_ENVOI, **{"Content-Range": f"bytes {plage}/{taille}"})
                if reponse.status != 308:
                    [self.recents[nom]] = _lire(reponse, "id")
                    return
                with reponse:
                    recu = re.fullmatch(r"bytes=0-(\d+)", reponse.headers.get("Range") or "")
                suite = int(recu[1]) + 1 if recu else 0  # Google peut n'avoir gardé qu'une partie du morceau
                if not debut < suite <= debut + len(morceau):
                    raise ErreurSauvegarde(_("Google a interrompu l'envoi : réessayez plus tard"))
                debut = suite

    def recevoir(self, nom, chemin):
        trouves = [f["id"] for f in self._fichiers() if f["name"] == nom]
        if not trouves:
            raise ErreurSauvegarde(_("cette sauvegarde n'est plus dans Google Drive : choisissez-en une autre"))
        with self._api("GET", f"files/{quote(trouves[-1], safe='')}", alt="media") as reponse, open(chemin, "wb") as cible:
            shutil.copyfileobj(reponse, cible, BLOC)

    def supprimer(self, nom):
        trouves = {f["id"] for f in self._fichiers() if f["name"] == nom}
        if nom in self.recents:
            trouves.add(self.recents.pop(nom))
        for identifiant in trouves:  # Drive accepte plusieurs fichiers du même nom
            self._api("DELETE", f"files/{quote(identifiant, safe='')}").close()


def adresse_retour():
    """À déclarer telle quelle dans la console Google. D'après URL_PUBLIQUE et non la requête, que le proxy peut changer."""
    return settings.URL_PUBLIQUE + reverse("reglages_sauvegardes_google")


def code_secret(emplacement):
    """Celui enregistré, vide s'il n'y en a pas ou s'il est illisible."""
    enregistre = dechiffrer(emplacement.mot_de_passe) if emplacement.mot_de_passe else None
    return json.loads(enregistre)[0] if enregistre else ""


def demander(client):
    """Ouvre une demande de connexion pour (ID client, code secret). À garder côté serveur ; seule `connexion` (la page de Google) se montre."""
    cle, secret = client
    parties = urlsplit(settings.URL_PUBLIQUE)
    if parties.scheme != "https" and parties.hostname not in ("localhost", "127.0.0.1"):
        raise ErreurSauvegarde(_("Google exige une adresse en https : mettez-la dans URL_PUBLIQUE (.env), puis redémarrez l'application"))
    preuve, etat = secrets.token_urlsafe(64), secrets.token_urlsafe(32)
    empreinte = base64.urlsafe_b64encode(hashlib.sha256(preuve.encode()).digest()).decode().rstrip("=")
    return {
        "cle": cle,
        "connexion": "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": cle, "redirect_uri": adresse_retour(), "response_type": "code", "scope": PORTEE, "access_type": "offline", "prompt": "consent",
            "state": etat, "code_challenge": empreinte, "code_challenge_method": "S256",
        }),
        "jeton": chiffrer(json.dumps([preuve, etat, secret])),
        "heure": time.time(),
    }


def _secrets(demande):
    return json.loads(dechiffrer(demande["jeton"]))


def etat_valide(demande, etat):
    return constant_time_compare(_secrets(demande)[1], etat)


def renouveler(demande):
    """La même demande, avec un `state` et une preuve neufs : ceux d'avant ne servent qu'une fois."""
    return demande | demander((demande["cle"], _secrets(demande)[2])) | {"heure": demande["heure"]}


@contextmanager
def _ou_revoquer(emplacement):
    """En cas d'échec, l'accès reçu est révoqué."""
    try:
        with sauvegarde._erreurs():
            yield
    except ErreurSauvegarde as e:
        if not revoquer(emplacement):
            raise ErreurSauvegarde(f"{e}. {avis_revocation()}") from e
        raise


def recevoir(demande):
    """L'emplacement avec son accès, obtenu contre `demande["code"]`, pas encore vérifié ni enregistré."""
    if not demande["code"]:
        raise ErreurSauvegarde(_("Google n'a pas donné son accord : cliquez de nouveau sur « Se connecter avec Google »"))
    preuve, _etat, secret = _secrets(demande)
    try:
        jeton, portees = _lire(_oauth("token", grant_type="authorization_code", code=demande["code"], client_id=demande["cle"], client_secret=secret, code_verifier=preuve, redirect_uri=adresse_retour()), "refresh_token", "scope")
    except AccesRetire as e:
        raise ErreurSauvegarde(_("la réponse de Google a expiré : cliquez de nouveau sur « Se connecter avec Google »")) from e
    # Le numéro de projet, en tête de l'ID client : Google révoque par projet et par compte.
    emplacement = EmplacementSauvegarde(mode="google", url=f"https://drive.google.com/{demande['cle'].partition('-')[0].partition('.')[0]}", identifiant=demande["cle"])
    emplacement.definir_mot_de_passe(json.dumps([secret, jeton]))
    with _ou_revoquer(emplacement):
        if PORTEE not in portees.split():
            raise ErreurSauvegarde(_("l'accès à Google Drive n'a pas été accordé : cliquez de nouveau sur « Se connecter avec Google » et cochez la case de Google Drive si Google la montre"))
        [compte] = _lire(sauvegarde.destination(emplacement)._api("GET", "about", fields="user(permissionId)"), "user")
        if not isinstance(compte, dict) or not compte.get("permissionId"):
            raise _incomprehensible()
    emplacement.url += f"/{quote(str(compte['permissionId']), safe='')}"
    return emplacement


def raccorder(emplacement, dossier):
    """Fait l'essai dans ce dossier, créé s'il manque. Vrai s'il est déjà utilisé (`sauvegarde.occupe`)."""
    emplacement.url += f"/{quote(dossier)}"
    with _ou_revoquer(emplacement):
        sauvegarde.verifier_destination(emplacement)
        return sauvegarde.occupe(emplacement)


def revoquer(emplacement):
    """Retire l'accès chez Google. Faux si ce n'est pas fait : à dire à l'administrateur (`avis_revocation`).

    Révoquer un jeton retire tout l'accès du projet Google à ce compte, donc aussi un jeton plus récent :
    rien n'est révoqué si l'emplacement enregistré s'en sert, ni quand les envois sont suspendus (la vraie instance s'en sert peut-être).
    """
    acces = separer(emplacement.url)[0] + "/"
    if any(url.startswith(acces) for url in EmplacementSauvegarde.objects.filter(mode="google").values_list("url", flat=True)):
        return True
    if sauvegarde.suspension():
        return False
    try:
        with sauvegarde._erreurs():
            _oauth("revoke", token=sauvegarde.destination(emplacement).jeton).close()
    except AccesRetire:  # déjà retiré depuis Google
        return True
    except ErreurSauvegarde:
        return False
    return True


def retrait():
    return _("retirez votre application sur myaccount.google.com/connections (si Google Drive reste un emplacement ici, connectez-vous de nouveau ensuite)")


def avis_revocation():
    return _("L'accès donné à l'application n'a pas été révoqué : %s.") % retrait()
