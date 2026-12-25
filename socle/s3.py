"""Destination « Stockage compatible S3 » : API S3 signée (AWS Signature Version 4), adresses de la forme https://service/espace/dossier/fichier.

Mêmes méthodes que les destinations de `sauvegarde`. Les échecs ne citent jamais la réponse du service : elle peut contenir la clé d'accès et la signature.
"""

import hashlib
import hmac
import http.client
import logging
import os
import re
import shutil
import urllib.error
import urllib.request
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from django.utils.timezone import localtime
from django.utils.translation import gettext as _

from . import sauvegarde
from .sauvegarde import BLOC, ErreurSauvegarde

MORCEAU = 16 * BLOC  # au-delà, envoi en plusieurs morceaux ; un seul est en mémoire à la fois
MORCEAUX_MAX = 10_000  # limite de S3
DELAI = 60
DELAI_ASSEMBLAGE = 300  # le service réunit les morceaux avant de répondre


def signer(methode, url, entetes, region, cle, secret):
    """En-tête Authorization. `entetes` : tous ceux à signer, en minuscules, dont x-amz-date et x-amz-content-sha256 ; l'hôte est ajouté."""
    parties = urlsplit(url)
    entetes = {"host": parties.netloc} | entetes
    noms = ";".join(sorted(entetes))
    parametres = sorted((quote(n, safe=""), quote(v, safe="")) for n, v in parse_qsl(parties.query, keep_blank_values=True))
    requete = "\n".join([
        methode, parties.path, "&".join(f"{n}={v}" for n, v in parametres),
        *(f"{n}:{entetes[n]}" for n in sorted(entetes)), "", noms, entetes["x-amz-content-sha256"],
    ])
    instant = entetes["x-amz-date"]
    portee = f"{instant[:8]}/{region}/s3/aws4_request"
    a_signer = f"AWS4-HMAC-SHA256\n{instant}\n{portee}\n{hashlib.sha256(requete.encode()).hexdigest()}"
    clef = f"AWS4{secret}".encode()
    for texte in (*portee.split("/"), a_signer):
        clef = hmac.digest(clef, texte.encode(), "sha256")
    return f"AWS4-HMAC-SHA256 Credential={cle}/{portee},SignedHeaders={noms},Signature={clef.hex()}"


def _refus(e):
    """Message pour une réponse d'erreur, d'après son code S3 ; à défaut, d'après son code HTTP."""
    code = ""
    with e, suppress(OSError, http.client.HTTPException, ElementTree.ParseError):
        code = ElementTree.fromstring(e.read(100_000)).findtext("{*}Code") or ""
    cle = _("la clé d'accès est refusée : ressaisissez la clé d'accès et la clé secrète dans Réglages › Sauvegardes")
    region = _("la région ou l'adresse du service ne correspond pas à cet espace : corrigez-les dans Réglages › Sauvegardes")
    place = _("il n'y a plus de place : libérez-en, ou augmentez la limite chez votre fournisseur")
    texte = {
        "InvalidAccessKeyId": cle,
        "SignatureDoesNotMatch": _("la clé secrète ou la région est refusée : ressaisissez-les dans Réglages › Sauvegardes"),
        "RequestTimeTooSkewed": _("l'heure de ce serveur est fausse : réglez-la, puis réessayez"),
        "NoSuchBucket": _("cet espace n'existe pas à cette adresse : vérifiez son nom et l'adresse du service dans Réglages › Sauvegardes"),
        "NoSuchKey": _("cette sauvegarde n'est plus dans l'espace : choisissez-en une autre"),
        "AuthorizationHeaderMalformed": region,
        "PermanentRedirect": region,
        "TemporaryRedirect": region,
        "QuotaExceeded": place,
    }.get(code) or {
        301: region, 302: region, 307: region, 308: region,
        401: cle,
        403: _("cette clé n'a pas les droits nécessaires : autorisez-la, chez votre fournisseur, à lister, lire, écrire et effacer dans cet espace"),
        404: _("espace introuvable : vérifiez son nom et l'adresse du service dans Réglages › Sauvegardes"),
        507: place,
    }.get(e.code)
    if not texte:
        return sauvegarde._injoignable(e)
    return f"{texte} (HTTP {e.code}{f', {code}' if re.fullmatch('[A-Za-z]{1,60}', code) else ''})"


class S3:
    def __init__(self, url, region, cle, secret):
        parties = sauvegarde.adresse_sure(url)
        self.region, self.cle, self.secret = region, cle, secret
        espace, _barre, dossier = unquote(parties.path).strip("/").partition("/")
        self.prefixe = f"{dossier}/" if dossier else ""
        self.espace = f"https://{parties.netloc}/{quote(espace)}"
        self.ouvreur = urllib.request.build_opener(sauvegarde._SansRedirection)

    def _demande(self, methode, nom=None, donnees=None, delai=DELAI, **parametres):
        """Sur le fichier `nom` du dossier, ou sur l'espace entier sans lui."""
        url = self.espace if nom is None else f"{self.espace}/{quote(self.prefixe + nom)}"
        if parametres:
            url += "?" + urlencode(parametres, quote_via=quote)
        entetes = {
            "x-amz-content-sha256": hashlib.sha256(donnees or b"").hexdigest(),
            "x-amz-date": f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}",
        }
        entetes["Authorization"] = signer(methode, url, entetes, self.region, self.cle, self.secret)
        if donnees is not None:
            entetes["Content-Type"] = "application/octet-stream"
        demande = urllib.request.Request(url, data=donnees, headers=entetes, method=methode)
        try:
            return self.ouvreur.open(demande, timeout=delai)
        except urllib.error.HTTPError as e:
            raise ErreurSauvegarde(_refus(e)) from e

    def _xml(self, *args, **parametres):
        with self._demande(*args, **parametres) as reponse:
            return ElementTree.fromstring(reponse.read().strip())  # des espaces précèdent parfois la réponse, pour faire patienter

    def noms(self):
        noms, suite = [], {}
        while True:
            page = self._xml("GET", **{"list-type": "2", "prefix": self.prefixe, "delimiter": "/"}, **suite)
            noms += [cle.text.removeprefix(self.prefixe) for cle in page.findall("{*}Contents/{*}Key") if cle.text]
            jeton = page.findtext("{*}NextContinuationToken")
            if page.findtext("{*}IsTruncated") != "true" or not jeton or jeton == suite.get("continuation-token"):
                return noms
            suite = {"continuation-token": jeton}

    def envoyer(self, chemin, nom):
        taille = os.path.getsize(chemin)
        with open(chemin, "rb") as source:
            if taille <= MORCEAU:  # le fichier n'apparaît qu'une fois reçu en entier
                self._demande("PUT", nom, source.read()).close()
            else:
                self._effacer_restes()  # avant l'envoi : leur place compte dans l'espace
                self._par_morceaux(source, nom, max(MORCEAU, -(-taille // MORCEAUX_MAX)))

    def _effacer_restes(self):
        """Morceaux laissés par un arrêt brutal, que `noms` ne montre pas : nos sauvegardes de plus d'un jour seulement, une autre peut être en cours."""
        hier = f"{localtime() - timedelta(days=1):%Y%m%d-%H%M%S}"
        try:
            with sauvegarde._erreurs():
                for envoi in self._xml("GET", uploads="", prefix=f"{self.prefixe}lmp-").findall("{*}Upload"):
                    nom = envoi.findtext("{*}Key", "").removeprefix(self.prefixe)
                    if (m := sauvegarde.NOM.fullmatch(nom)) and m[1] < hier:
                        self._demande("DELETE", nom, uploadId=envoi.findtext("{*}UploadId", "")).close()
        except ErreurSauvegarde as e:  # service ou clé sans cette possibilité : la sauvegarde se fait quand même
            logging.getLogger(__name__).warning("Restes d'envois interrompus non effacés : %s", e)

    def _par_morceaux(self, source, nom, longueur):
        envoi = self._xml("POST", nom, b"", uploads="").findtext("{*}UploadId")
        if not envoi:
            raise ErreurSauvegarde(_("le service n'accepte pas l'envoi en plusieurs morceaux : vérifiez qu'il est compatible S3"))
        try:
            liste = ""
            for numero, morceau in enumerate(iter(lambda: source.read(longueur), b""), 1):
                with self._demande("PUT", nom, morceau, partNumber=str(numero), uploadId=envoi) as reponse:
                    liste += f"<Part><PartNumber>{numero}</PartNumber><ETag>{escape(reponse.headers.get('ETag', ''))}</ETag></Part>"
            corps = f'<CompleteMultipartUpload xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{liste}</CompleteMultipartUpload>'
            fin = self._xml("POST", nom, corps.encode(), DELAI_ASSEMBLAGE, uploadId=envoi)
            if not fin.tag.endswith("CompleteMultipartUploadResult"):  # S3 peut annoncer un échec dans une réponse HTTP 200
                raise ErreurSauvegarde(_("le service n'a pas pu assembler les morceaux de la sauvegarde : réessayez plus tard"))
        except BaseException:
            with suppress(OSError, http.client.HTTPException, ErreurSauvegarde):
                self._demande("DELETE", nom, uploadId=envoi).close()
            raise

    def recevoir(self, nom, chemin):
        with self._demande("GET", nom) as reponse, open(chemin, "wb") as cible:
            shutil.copyfileobj(reponse, cible, BLOC)

    def supprimer(self, nom):
        self._demande("DELETE", nom).close()
