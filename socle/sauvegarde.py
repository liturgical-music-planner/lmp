"""Sauvegardes chiffrées de la base et des fichiers envoyés, déposées à chaque `EmplacementSauvegarde` (dossier local, Nextcloud, WebDAV, S3, Dropbox, Google Drive).

Interface : `ReglageSauvegarde.charger()`, `EmplacementSauvegarde`, `verifier_destination()`, `nouvelle_phrase()`,
`sauvegarder()`, `lister()`. Tout échec prévisible lève `ErreurSauvegarde`, avec un message à montrer.

Fichier : en-tête (magie, coût scrypt, sel, aléa) puis blocs AES-GCM. La clé du fichier est dérivée de la clé de la phrase
et de l'aléa ; le nonce porte le rang du bloc et « dernier bloc » : troncature, ajout et réordonnancement sont détectés.
"""

import base64
import copy
import fcntl
import http.client
import io
import logging
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.db.models import Q
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.utils.timezone import localdate, localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import get_language, override

from .chiffrement import chiffrer, dechiffrer
from .emails import envoyer_compte, mail_configure
from .langues import langue_de, plus_tard
from .models import EmplacementSauvegarde, Notification, ReglageSauvegarde, Utilisateur

MAGIE = b"MUSAUV1\n"
DELAI_LISTE = 10  # secondes : une page attend la liste des sauvegardes de tous les emplacements
COUT = 17  # scrypt n = 2**17 (128 Mo de mémoire)
BLOC = 1024 * 1024
ENTETE = len(MAGIE) + 1 + 16 + 16
PHRASE_MIN = 12
NOM = re.compile(r"lmp-(\d{8}-\d{6})\.sauvegarde(\.partiel)?")
MARQUEUR = "lmp-instance-"  # début du nom du fichier laissé par chaque installation dans son dossier distant, jamais purgé (hors NOM)
TEMPORAIRE = ".restauration"  # sous-dossier de travail dans les fichiers envoyés, jamais sauvegardé
ANCIENS = f"{TEMPORAIRE}-anciens-"  # les fichiers remplacés, gardés jusqu'à la fin de la restauration
ARCHIVE = f"{TEMPORAIRE}-archive"  # la sauvegarde à reprendre si la restauration est interrompue, encore chiffrée
FERMEE = f"{TEMPORAIRE}-acces-ferme"  # l'application ne répond plus tant qu'une restauration en ligne n'est pas finie ; effacé avant ANCIENS (ordre des noms)
SUSPENDUS = ".envois-suspendus"  # dans les fichiers envoyés et non dans la base : vaut aussi pour une base restaurée à l'ancien schéma
DELAI_NOUVEL_ESSAI = timedelta(hours=6)  # après un échec, pour les lancements automatiques


class ErreurSauvegarde(Exception):
    pass


class RestaurationInterrompue(ErreurSauvegarde):
    """La base est déjà remplacée, les fichiers pas tous."""


# Chiffrement


def deriver(phrase, sel, cout=COUT):
    phrase = unicodedata.normalize("NFC", phrase.strip()).encode()
    return Scrypt(salt=sel, length=32, n=2**cout, r=8, p=1).derive(phrase)


def _aes(cle, alea):
    return AESGCM(HKDF(SHA256(), 32, salt=alea, info=b"sauvegarde").derive(cle))


def _nonce(rang, dernier):
    return rang.to_bytes(11, "big") + bytes([dernier])


class Chiffreur:
    """Fichier en écriture seule : chiffre par blocs vers `sortie`. `fermer()` écrit le dernier bloc."""

    def __init__(self, sortie, cle, sel):
        alea = os.urandom(16)
        self.entete = MAGIE + bytes([COUT]) + sel + alea
        self.sortie, self.aes, self.tampon, self.rang = sortie, _aes(cle, alea), bytearray(), 0
        sortie.write(self.entete)

    def _bloc(self, clair, dernier):
        self.sortie.write(self.aes.encrypt(_nonce(self.rang, dernier), clair, self.entete))
        self.rang += 1

    def write(self, donnees):
        self.tampon += donnees
        # Toujours garder de quoi faire un dernier bloc.
        while len(self.tampon) > BLOC:
            self._bloc(bytes(self.tampon[:BLOC]), False)
            del self.tampon[:BLOC]
        return len(donnees)

    def fermer(self):
        self._bloc(bytes(self.tampon), True)


class Dechiffreur:
    """Fichier en lecture seule : ne rend que des octets authentifiés."""

    def __init__(self, entree, phrase):
        self.entree, self.entete = entree, entree.read(ENTETE)
        cout = self.entete[len(MAGIE)] if len(self.entete) == ENTETE else 0
        if not self.entete.startswith(MAGIE) or not 1 <= cout <= 20:
            raise ErreurSauvegarde(_("Ce fichier n'est pas une sauvegarde. Donnez un fichier « lmp-….sauvegarde » ; « python manage.py restore », sans argument, les liste."))
        sel, alea = self.entete[-32:-16], self.entete[-16:]
        self.aes, self.rang, self.tampon, self.fini = _aes(deriver(phrase, sel, cout), alea), 0, bytearray(), False
        self.suivant = entree.read(BLOC + 16)

    def _bloc(self):
        chiffre, self.suivant = self.suivant, self.entree.read(BLOC + 16)
        self.fini = not self.suivant
        try:
            self.tampon += self.aes.decrypt(_nonce(self.rang, self.fini), chiffre, self.entete)
        except InvalidTag:
            raise ErreurSauvegarde(_("Phrase secrète incorrecte, ou sauvegarde abîmée ou incomplète. Recommencez avec la phrase notée hors du serveur ; si elle est juste, prenez une autre sauvegarde.")) from None
        self.rang += 1

    def read(self, taille=BLOC):
        while len(self.tampon) < taille and not self.fini:
            self._bloc()
        rendu = bytes(self.tampon[:taille])
        del self.tampon[:taille]
        return rendu


# Destinations : noms(), envoyer(chemin, nom), recevoir(nom, chemin), supprimer(nom)


class Local:
    def __init__(self):
        self.dossier = Path(settings.DOSSIER_SAUVEGARDES)

    def noms(self):
        return [f.name for f in self.dossier.iterdir() if f.is_file()]

    def envoyer(self, chemin, nom):
        partiel = self.dossier / f"{nom}.partiel"
        try:
            with open(chemin, "rb") as source, open(partiel, "wb") as cible:
                shutil.copyfileobj(source, cible, BLOC)
                cible.flush()
                os.fsync(cible.fileno())
            os.replace(partiel, self.dossier / nom)
        finally:
            partiel.unlink(missing_ok=True)

    def recevoir(self, nom, chemin):
        shutil.copyfile(self.dossier / nom, chemin)

    def supprimer(self, nom):
        (self.dossier / nom).unlink(missing_ok=True)


class _SansRedirection(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # une redirection emporterait le mot de passe ailleurs
        return None


def adresse_sure(url):
    parties = urlsplit(url)
    if parties.scheme != "https" or not parties.hostname or "@" in parties.netloc:
        raise ErreurSauvegarde(_("L'adresse doit commencer par https://, sans identifiant dedans. Corrigez-la dans Réglages › Sauvegardes."))
    return parties


class WebDAV:
    def __init__(self, url, identifiant, mot_de_passe):
        adresse_sure(url)
        self.url = quote(url.rstrip("/") + "/", safe=":/?&=%~!$'()*+,;@[]")  # accents et espaces ; les % déjà là restent
        self.acces = "Basic " + base64.b64encode(f"{identifiant}:{mot_de_passe}".encode()).decode()
        self.ouvreur = urllib.request.build_opener(_SansRedirection)

    def _demande(self, methode, nom="", data=None, **entetes):
        entetes = {"Authorization": self.acces, **{c.replace("_", "-"): v for c, v in entetes.items()}}
        demande = urllib.request.Request(self.url + quote(nom), data=data, headers=entetes, method=methode)
        return self.ouvreur.open(demande, timeout=60)

    def creer(self):
        try:
            self._demande("MKCOL").close()
        except urllib.error.HTTPError as e:
            if e.code == 405:  # le dossier existe déjà
                return
            parent = self.url.rstrip("/").rsplit("/", 1)[0] + "/"
            if e.code != 409 or urlsplit(self.url).path == "/":  # 409 : le dossier parent manque
                raise
            dessus = copy.copy(self)
            dessus.url = parent
            dessus.creer()
            self._demande("MKCOL").close()

    def noms(self):
        with self._demande("PROPFIND", Depth="1") as reponse:
            arbre = ElementTree.fromstring(reponse.read())
        return [unquote(e.text.rstrip("/")).rsplit("/", 1)[-1] for e in arbre.iter("{DAV:}href") if e.text]

    def envoyer(self, chemin, nom):
        partiel = f"{nom}.partiel"
        try:
            with open(chemin, "rb") as source:
                # Sans type, urllib annonce un formulaire : Nextcloud charge alors tout le fichier en mémoire (HTTP 500).
                self._demande("PUT", partiel, source, Content_Type="application/octet-stream", Content_Length=str(os.path.getsize(chemin))).close()
            self._demande("MOVE", partiel, Destination=self.url + quote(nom), Overwrite="T").close()
        except OSError:
            with suppress(OSError):
                self.supprimer(partiel)
            raise

    def recevoir(self, nom, chemin):
        with self._demande("GET", nom) as reponse, open(chemin, "wb") as cible:
            shutil.copyfileobj(reponse, cible, BLOC)

    def supprimer(self, nom):
        self._demande("DELETE", nom).close()


def destination(emplacement):
    if emplacement.mode == "local":
        return Local()
    secret = dechiffrer(emplacement.mot_de_passe)
    if secret is None:
        raise ErreurSauvegarde(_("Le mot de passe ou la clé secrète de la destination est à saisir de nouveau dans Réglages › Sauvegardes (pour Nextcloud, Dropbox ou Google Drive, connectez-vous de nouveau)."))
    if emplacement.mode in ("nextcloud", "webdav", "kdrive", "pcloud"):
        return WebDAV(emplacement.url, emplacement.identifiant, secret)
    if emplacement.mode == "s3":
        from .s3 import S3  # s3 importe ce module

        return S3(emplacement.url, emplacement.region, emplacement.identifiant, secret)
    if emplacement.mode == "dropbox":
        from .dropbox import Dropbox  # dropbox importe ce module

        return Dropbox(emplacement.url, emplacement.identifiant, secret)
    if emplacement.mode == "google":
        from .google import Google  # google importe ce module

        return Google(emplacement.url, emplacement.identifiant, secret)
    raise ErreurSauvegarde(_("Ce mode de sauvegarde n'est pas pris en charge. Choisissez la destination dans Réglages › Sauvegardes."))


def _injoignable(e):
    """Ce qui cloche chez la destination distante, en mots courants ; le détail technique reste entre parenthèses."""
    if isinstance(e, urllib.error.HTTPError):
        texte = {
            401: _("l'identifiant ou le mot de passe est refusé : corrigez-les dans Réglages › Sauvegardes (pour Nextcloud, connectez-vous de nouveau)"),
            403: _("ce compte n'a pas le droit d'écrire dans ce dossier : donnez-lui ce droit, ou changez de dossier dans Réglages › Sauvegardes"),
            404: _("le dossier n'existe pas : vérifiez l'adresse dans Réglages › Sauvegardes"),
            409: _("le dossier n'existe pas : vérifiez l'adresse dans Réglages › Sauvegardes"),
            507: _("il n'y a plus de place : libérez-en sur le serveur de destination"),
        }.get(e.code, _("le serveur a répondu par une erreur : réessayez, puis consultez son journal"))
        return f"{texte} (HTTP {e.code})"
    cause = getattr(e, "reason", e)
    if isinstance(cause, socket.gaierror):
        texte = _("l'adresse est introuvable : vérifiez le nom du serveur dans Réglages › Sauvegardes")
    elif isinstance(cause, ssl.SSLCertVerificationError):
        texte = _("son certificat de sécurité n'est pas reconnu : corrigez-le sur le serveur de destination")
    else:
        texte = _("le serveur est injoignable : vérifiez qu'il est allumé, et l'adresse dans Réglages › Sauvegardes")
    return f"{texte} ({str(cause)[:200]})"


@contextmanager
def _erreurs():
    """Les échecs du disque, du réseau et des outils PostgreSQL deviennent des messages."""
    try:
        yield
    except (urllib.error.URLError, ConnectionError, TimeoutError, http.client.HTTPException) as e:
        raise ErreurSauvegarde(_injoignable(e)) from e
    except (OSError, ValueError, http.client.HTTPException, ElementTree.ParseError, tarfile.TarError) as e:
        raise ErreurSauvegarde(_("Lecture ou écriture impossible : %s. Vérifiez la place libre et les droits des dossiers sur le serveur.") % str(e)[:500]) from e
    except subprocess.CalledProcessError as e:
        raise ErreurSauvegarde(_("%(outil)s a échoué. Vérifiez que la base de données est démarrée (docker compose ps). Détail : %(detail)s")
                               % {"outil": e.cmd[0], "detail": e.stderr.decode(errors="replace")[-400:]}) from e


def lister(emplacement):
    """Noms des sauvegardes complètes, la plus récente en premier."""
    with _erreurs():
        noms = destination(emplacement).noms()
    return sorted((n for n in noms if (m := NOM.fullmatch(n)) and not m[2]), reverse=True)


def lister_ensemble(emplacements):
    """(noms, erreur) de chacun, demandés tous à la fois : l'appelant attend DELAI_LISTE secondes au plus, quel que soit leur nombre."""
    langue = get_language()  # propre à chaque fil

    def demander(emplacement):
        with override(langue):
            try:
                return lister(emplacement), None
            except ErreurSauvegarde as erreur:
                return [], erreur

    fils = ThreadPoolExecutor(max(len(emplacements), 1))
    demandes = [fils.submit(demander, e) for e in emplacements]
    fils.shutdown(wait=False)  # une demande trop lente finit seule, à son propre délai, sans être attendue
    wait(demandes, DELAI_LISTE)
    trop_long = ErreurSauvegarde(_injoignable(TimeoutError("timed out")))
    return [d.result() if d.done() else ([], trop_long) for d in demandes]


def verifier_destination(emplacement):
    """Écrit puis efface un petit fichier : à appeler avant d'enregistrer les réglages."""
    with _erreurs(), tempfile.NamedTemporaryFile() as essai:
        cible = destination(emplacement)
        if emplacement.mode in ("nextcloud", "kdrive", "pcloud"):  # pour ceux-là, le dossier est créé s'il manque
            cible.creer()
        essai.write(b"essai")
        essai.flush()
        cible.envoyer(essai.name, "essai-lmp.txt")
        cible.supprimer("essai-lmp.txt")


def marqueur():
    """Tiré de la clé secrète : le même après une restauration avec le même .env."""
    return f"{MARQUEUR}{salted_hmac('sauvegarde.marqueur', '').hexdigest()[:16]}.txt"


def occupe(emplacement):
    """Vrai si le dossier contient des sauvegardes, ou le marqueur d'une autre installation."""
    with _erreurs():
        noms = destination(emplacement).noms()
    return any((m := NOM.fullmatch(n)) and not m[2] or n.startswith(MARQUEUR) and n != marqueur() for n in noms)


def marquer(emplacement):
    """Signale aux autres installations que ce dossier distant est pris. Un échec est sans conséquence ici."""
    if emplacement.mode == "local":
        return
    try:
        with _erreurs(), tempfile.NamedTemporaryFile() as fichier:
            cible = destination(emplacement)
            if marqueur() not in cible.noms():
                fichier.write("Une installation de l'application envoie ses sauvegardes dans ce dossier. Gardez ce fichier.\n".encode())
                fichier.flush()
                cible.envoyer(fichier.name, marqueur())
    except ErreurSauvegarde as e:
        logging.getLogger(__name__).warning("Marqueur de sauvegarde non déposé : %s", e)


# Sauvegarde


def postgresql(programme, *arguments, **env):
    """Le mot de passe passe par l'environnement, jamais par la ligne de commande."""
    base = connection.settings_dict
    env = os.environ | {
        "PGHOST": base["HOST"] or "", "PGPORT": str(base["PORT"] or 5432), "PGUSER": base["USER"],
        "PGPASSWORD": base["PASSWORD"], "PGDATABASE": base["NAME"],
    } | env
    subprocess.run([programme, *arguments], env=env, check=True, capture_output=True)


def _sans_temporaires(membre):
    return None if membre.name.startswith((f"fichiers/{TEMPORAIRE}", f"fichiers/{SUSPENDUS}")) else membre


# Une restauration ne doit rouvrir ni une session, ni l'accès d'un assistant révoqué depuis.
SANS_DONNEES = ("django_session", "oauth2_provider_accesstoken", "oauth2_provider_refreshtoken", "oauth2_provider_grant")


def _ecrire(chemin, travail, cle, sel):
    dump = travail / "base.dump"
    postgresql("pg_dump", "--format=custom", *(f"--exclude-table-data={table}" for table in SANS_DONNEES), f"--file={dump}")
    with open(chemin, "wb") as sortie:
        chiffreur = Chiffreur(sortie, cle, sel)
        # dereference : contenu des liens plutôt que liens, refusés à la restauration.
        with tarfile.open(fileobj=chiffreur, mode="w|", dereference=True) as archive:
            archive.add(dump, "base.dump")
            if os.path.isdir(settings.MEDIA_ROOT):
                archive.add(settings.MEDIA_ROOT, "fichiers", filter=_sans_temporaires)
        chiffreur.fermer()


@contextmanager
def _verrou():
    """Une seule sauvegarde à la fois, et jamais pendant une restauration ; un verrou de plus de 6 heures vient d'un processus mort."""
    with restauration_unique():
        if texte := restauration_inachevee() or suspension():
            raise ErreurSauvegarde(texte)
        with _verrou_en_base() as reglage:
            yield reglage


@contextmanager
def _verrou_en_base():
    ReglageSauvegarde.charger()
    libre = Q(en_cours_depuis=None) | Q(en_cours_depuis__lt=now() - timedelta(hours=6))
    if not ReglageSauvegarde.objects.filter(libre).update(en_cours_depuis=now()):
        raise ErreurSauvegarde(_("Une sauvegarde est déjà en cours. Attendez qu'elle se termine, puis recommencez."))
    try:
        yield ReglageSauvegarde.charger()
    finally:
        ReglageSauvegarde.objects.update(en_cours_depuis=None)


def _resume(echecs):
    return " ; ".join(f"{emplacement} : {message}" for emplacement, message in echecs.items())


def _noter(emplacement, **etat):
    """Sans effet si l'emplacement a changé de dossier depuis le début de la sauvegarde : cet état n'est plus le sien."""
    EmplacementSauvegarde.objects.filter(pk=emplacement.pk, url=emplacement.url).update(**etat)


def _noter_echecs(echecs):
    """Note l'échec de chaque emplacement ({emplacement: message}) et prévient les administrateurs, dans l'application et par e-mail."""
    # Au plus un avis par jour : une panne est retentée plusieurs fois (DELAI_NOUVEL_ESSAI).
    deja_prevenus = EmplacementSauvegarde.objects.filter(pk__in=[e.pk for e in echecs], echec_le__date=localdate()).count() == len(echecs)
    for emplacement, message in echecs.items():
        _noter(emplacement, echec_le=now(), echec=message)
    logging.getLogger(__name__).error("Sauvegarde en échec : %s", _resume(echecs))
    if deja_prevenus:
        return
    administrateurs = list(Utilisateur.objects.filter(is_superuser=True, is_active=True))
    texte, lien = plus_tard(lambda: _("La sauvegarde a échoué : %s") % _resume(echecs)), reverse("reglages_sauvegardes")
    # Genre vide : aucun réglage du profil ne fait taire cet avis.
    Notification.objects.envoyer(Notification(destinataire=p, texte=texte, lien=lien, genre="", importante=True) for p in administrateurs)
    if mail_configure():
        adresse = settings.URL_PUBLIQUE + lien
        for p in administrateurs:
            try:
                with override(langue_de(p)):
                    envoyer_compte("code", p.email, _("Sauvegarde en échec"), f"{texte}\n\n{adresse}", adresse, _("Voir les sauvegardes"))
            except OSError as e:
                logging.getLogger(__name__).error("Avis d'échec de sauvegarde non envoyé (%s)", type(e).__name__)


def _faire(emplacements, cle, sel):
    """Fabrique une archive et la dépose à chaque emplacement. Renvoie son nom et les échecs ; lève si aucun ne l'a reçue."""
    if not emplacements:
        raise ErreurSauvegarde(_("Aucune destination de sauvegarde n'est choisie. Choisissez-en une dans Réglages › Sauvegardes."))
    nom, echecs = f"lmp-{localtime():%Y%m%d-%H%M%S}.sauvegarde", {}
    try:
        with _erreurs(), tempfile.TemporaryDirectory() as travail:
            chemin = Path(travail) / nom
            _ecrire(chemin, Path(travail), cle, sel)
            for emplacement in emplacements:
                try:
                    with _erreurs():
                        destination(emplacement).envoyer(chemin, nom)
                except ErreurSauvegarde as e:
                    echecs[emplacement] = str(e)
                else:
                    _noter(emplacement, reussie_le=now(), echec_le=None, echec="")
    except ErreurSauvegarde as e:  # l'archive elle-même : tous les emplacements sont concernés
        _noter_echecs(dict.fromkeys(emplacements, str(e)))
        raise
    if len(echecs) == len(emplacements):
        _noter_echecs(echecs)
        raise ErreurSauvegarde(_resume(echecs))
    return nom, echecs


def _purger(emplacement, garder):
    """Efface les sauvegardes trop anciennes (toutes si `a_vider`) sauf `garder`, et les restes d'envois interrompus."""
    limite = localtime().replace(tzinfo=None) - timedelta(days=emplacement.conservation_jours)
    hier = localtime().replace(tzinfo=None) - timedelta(days=1)
    with _erreurs():
        cible = destination(emplacement)
        for nom in cible.noms():
            if nom == garder or not (m := NOM.fullmatch(nom)):
                continue
            date = datetime.strptime(m[1], "%Y%m%d-%H%M%S")
            if emplacement.a_vider or (date < hier if m[2] else emplacement.conservation_jours and date < limite):
                cible.supprimer(nom)
    _noter(emplacement, a_vider=False)


def _terminer(emplacements, nom, echecs):
    """Purge les seuls emplacements qui ont reçu `nom` : ailleurs, les anciennes sauvegardes sont les dernières bonnes."""
    for emplacement in emplacements:
        if emplacement not in echecs:
            try:
                _purger(emplacement, nom)
            except ErreurSauvegarde as e:
                echecs[emplacement] = _("Sauvegarde faite, mais les anciennes n'ont pas pu être effacées : %s") % e
    if echecs:
        _noter_echecs(echecs)
        raise ErreurSauvegarde(_("Sauvegarde %(nom)s faite, avec des échecs. %(echecs)s") % {"nom": nom, "echecs": _resume(echecs)})
    return nom


def sauvegarder(si_due=False):
    """Vers tous les emplacements ; `si_due` : seulement ceux en retard, pour ne pas remplir les autres quand l'un est en panne."""
    with _verrou() as reglage:
        cle = dechiffrer(reglage.cle)
        if not cle:
            raise ErreurSauvegarde(_("La phrase secrète est à définir dans Réglages › Sauvegardes (compte administrateur)."))
        emplacements = _dus(reglage) if si_due else list(EmplacementSauvegarde.objects.all())
        return _terminer(emplacements, *_faire(emplacements, bytes.fromhex(cle), bytes.fromhex(reglage.sel)))


def nouvelle_phrase(phrase):
    """Sauvegarde avec la nouvelle phrase ; reçue par un emplacement au moins, elle est installée, et chaque emplacement
    efface ses anciennes sauvegardes dès qu'il en a reçu une nouvelle. Aucun ne l'a reçue : rien ne change."""
    if len(phrase.strip()) < PHRASE_MIN:
        raise ErreurSauvegarde(_("La phrase secrète doit faire au moins %d caractères : choisissez-en une plus longue.") % PHRASE_MIN)
    sel = os.urandom(16)
    cle = deriver(phrase, sel)
    with _verrou() as reglage:
        emplacements = list(EmplacementSauvegarde.objects.all())
        # installée avant le dump : la base sauvegardée doit porter la nouvelle clé, pas l'abandonnée
        ancienne = {"sel": reglage.sel, "cle": reglage.cle}
        ReglageSauvegarde.objects.update(sel=sel.hex(), cle=chiffrer(cle.hex()))
        try:
            nom, echecs = _faire(emplacements, cle, sel)
        except BaseException:
            ReglageSauvegarde.objects.update(**ancienne)
            raise
        for emplacement in emplacements:
            emplacement.a_vider = True
            _noter(emplacement, a_vider=True)
        return _terminer(emplacements, nom, echecs)


def _dus(reglage):
    return [
        e for e in EmplacementSauvegarde.objects.all()
        if (not e.reussie_le or (localdate() - localdate(e.reussie_le)).days >= reglage.frequence_jours)
        and (not e.echec_le or now() - e.echec_le >= DELAI_NOUVEL_ESSAI)
    ]


def est_due(reglage):
    return bool(not settings.DEMO and reglage.cle and not anciens_fichiers() and not suspension() and _dus(reglage))


def lancer(*options, phrase=None):
    """Dans un processus à part : la page demandée n'attend pas, et gunicorn ne l'interrompt pas.
    La phrase passe par l'entrée standard : ni dans les arguments, ni sur le disque."""
    processus = subprocess.Popen(
        [sys.executable, str(settings.BASE_DIR / "manage.py"), "backup", *options],
        stdin=subprocess.PIPE if phrase else subprocess.DEVNULL, start_new_session=True,
    )
    if phrase:
        processus.stdin.write(phrase.encode())
        processus.stdin.close()


def lancer_si_due():
    reglage = ReglageSauvegarde.objects.first()
    if reglage and est_due(reglage):
        lancer("--if-due")


def en_cours(reglage):
    return bool(reglage.en_cours_depuis and reglage.en_cours_depuis > now() - timedelta(hours=6))


def alerte_emplacement(reglage, emplacement):
    if emplacement.echec_le:
        return _("La dernière sauvegarde a échoué.")
    # Un jour de marge : la sauvegarde part dans la journée où elle devient due, pas à heure fixe.
    if emplacement.reussie_le and (localdate() - localdate(emplacement.reussie_le)).days > reglage.frequence_jours + 1:
        return _("La dernière sauvegarde réussie est trop ancienne.")
    return None


def alerte(reglage):
    """Ce qu'un administrateur doit savoir, tous emplacements réunis, ou None."""
    if texte := restauration_inachevee() or suspension():
        return texte
    emplacements = EmplacementSauvegarde.objects.all()
    if not (reglage and reglage.cle and emplacements):
        return _("Les sauvegardes ne sont pas configurées.")
    return " ".join(f"{e} : {texte}" for e in emplacements if (texte := alerte_emplacement(reglage, e))) or None


# Restauration


def anciens_fichiers():
    """Dossiers laissés par une restauration interrompue : les fichiers d'avant."""
    return sorted(Path(settings.MEDIA_ROOT).glob(f"{ANCIENS}*"))


def archives_gardees():
    return sorted((Path(settings.MEDIA_ROOT) / ARCHIVE).glob("*"))


def commande_restauration(nom, mode):
    """À copier dans un terminal du serveur : le nom vient d'un emplacement distant, il est donc cité pour le shell."""
    return f"docker compose run --rm app python manage.py restore {shlex.quote(nom)} --destination {mode}"


def restauration_inachevee():
    """Ce qu'il faut faire après une restauration interrompue, ou None."""
    if not anciens_fichiers():
        return None
    archive = next(iter(archives_gardees()), "<sauvegarde>")
    return _("Une restauration est en cours ou a été interrompue : aucune sauvegarde n'est faite en attendant. Si elle est interrompue, arrêtez l'application (docker compose stop app) et relancez-la jusqu'au bout : docker compose run --rm app python manage.py restore %s") % archive


def suspension():
    """Après une restauration, rien ne part ni ne s'efface avant `reprendre_envois()` : une copie d'essai a les emplacements de la vraie instance."""
    if not Path(settings.MEDIA_ROOT, SUSPENDUS).exists():
        return None
    return _("Cette instance a été restaurée : les envois de sauvegardes sont suspendus. Si c'est une copie d'essai, retirez les emplacements dans Réglages › Sauvegardes. Si c'est la vraie instance, vérifiez-les au même endroit, puis cliquez sur « Reprendre les envois ».")


def reprendre_envois():
    with restauration_unique():
        if texte := restauration_inachevee():
            raise ErreurSauvegarde(texte)
        with _erreurs():
            Path(settings.MEDIA_ROOT, SUSPENDUS).unlink(missing_ok=True)


@contextmanager
def restauration_unique():
    """Ni deux restaurations, ni une sauvegarde pendant une restauration. Verrou sur le dossier et non dans la base, que la restauration remplace. Libéré par le système si le processus meurt."""
    with _erreurs():
        dossier = os.open(settings.MEDIA_ROOT, os.O_RDONLY)
    try:
        try:
            fcntl.flock(dossier, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ErreurSauvegarde(_("Une sauvegarde ou une restauration est déjà en cours, peut-être lancée depuis une connexion coupée. Attendez qu'elle se termine, puis recommencez. Si elle ne finit pas, arrêtez l'application (docker compose stop app) ; pour une restauration, « docker ps » montre son conteneur : arrêtez-le avec « docker stop ».")) from None
        yield
    finally:
        os.close(dossier)


def _sans_lien(membre, dossier):
    """Un lien pourrait faire lire ou écrire hors du dossier ; les sauvegardes de l'application n'en contiennent pas."""
    if membre.issym() or membre.islnk():
        raise ErreurSauvegarde(_("Cette sauvegarde contient un lien (%s), ce que l'application n'écrit pas : elle est refusée. Ne restaurez que vos propres sauvegardes.") % membre.name)
    return tarfile.data_filter(membre, dossier)


def _verifier_version(travail):
    """Une base plus récente que ce code, ou étrangère à l'application, ne pourrait pas être mise à niveau."""
    liste = travail / "migrations.sql"
    postgresql("pg_restore", "--data-only", "--table=django_migrations", f"--file={liste}", str(travail / "base.dump"))
    lignes = [ligne.split("\t") for ligne in liste.read_text().splitlines()]
    faites = {(ligne[1], ligne[2]) for ligne in lignes if len(ligne) == 4}  # id, application, nom, date
    if not faites:
        raise ErreurSauvegarde(_("Cette sauvegarde ne contient pas la base de l'application."))
    code = MigrationLoader(None)
    if any(m not in code.disk_migrations and m[0] not in code.unmigrated_apps for m in faites):
        raise ErreurSauvegarde(_("Cette sauvegarde vient d'une version plus récente de l'application. Installez d'abord cette version, puis recommencez."))


def _remplacer_base(*arguments, avant=()):
    # Une seule transaction : un échec laisse la base telle quelle.
    postgresql(
        "psql", "--no-psqlrc", "--quiet", "--single-transaction", "--set=ON_ERROR_STOP=1", *avant,
        "--command=DROP SCHEMA public CASCADE", "--command=CREATE SCHEMA public", *arguments,
        PGOPTIONS="-c lock_timeout=30s",
    )


def _refus_si_compte():
    """Dans la transaction qui remplace la base : un compte créé pendant le déchiffrement ne peut pas être écrasé."""
    table = connection.ops.quote_name(Utilisateur._meta.db_table)
    return (
        f"--command=LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE",
        f"--command=DO $$ BEGIN IF EXISTS (SELECT FROM {table}) THEN RAISE EXCEPTION 'un compte existe'; END IF; END $$",
    )


def restaurer(chemin, phrase, garder=False, neuve=False):
    """Remplace la base et les fichiers. Tout est déchiffré et vérifié avant de toucher à quoi que ce soit.
    Les fichiers remplacés restent dans `anciens_fichiers()` : à l'appelant de finir par `effacer_restes()`.
    `garder` : `chemin` est une copie passagère, déplacée dans ARCHIVE pour pouvoir recommencer.
    `neuve` : seulement si aucun compte n'existe ; l'application est fermée (FERMEE) jusqu'à ce que l'appelant la rouvre."""
    medias = Path(settings.MEDIA_ROOT)
    with _erreurs(), tempfile.TemporaryDirectory(prefix=TEMPORAIRE, dir=medias, ignore_cleanup_errors=True) as travail:
        travail = Path(travail)
        with open(chemin, "rb") as source:
            clair = Dechiffreur(source, phrase)
            with tarfile.open(fileobj=clair, mode="r|") as archive:
                archive.extractall(travail, filter=_sans_lien)
            while clair.read():  # jusqu'au dernier bloc : une fin coupée doit se voir
                pass
        sql = travail / "base.sql"
        postgresql("pg_restore", "--no-owner", "--no-privileges", f"--file={sql}", str(travail / "base.dump"))
        if neuve:
            _verifier_version(travail)
        if garder:
            (medias / ARCHIVE).mkdir(exist_ok=True)
            os.replace(chemin, medias / ARCHIVE / Path(chemin).name)
        connection.close()
        anciens = medias / f"{ANCIENS}{datetime.now():%Y%m%d-%H%M%S-%f}"
        anciens.mkdir()  # avant la base : après une coupure, sa présence dit qu'il faut recommencer
        marque, deja_suspendus = medias / SUSPENDUS, bool(suspension())
        try:
            marque.touch()  # avant la base aussi : aucun instant où la base restaurée pourrait envoyer
            if neuve:
                (medias / FERMEE).mkdir()
            os.sync()  # coupure de courant : marque et nouveaux fichiers doivent être sur le disque avant que la base change
            _remplacer_base(f"--file={sql}", avant=_refus_si_compte() if neuve else ())
        except BaseException as e:
            if neuve:
                with suppress(FileNotFoundError):
                    (medias / FERMEE).rmdir()
            anciens.rmdir()
            if isinstance(e, Exception) and not deja_suspendus:  # interruption au clavier : la base a pu changer, la marque reste
                marque.unlink(missing_ok=True)
            if garder and not anciens_fichiers():
                shutil.rmtree(medias / ARCHIVE)
            raise
        try:
            for ancien in list(medias.iterdir()):
                if not ancien.name.startswith((TEMPORAIRE, SUSPENDUS)):
                    ancien.rename(anciens / ancien.name)
            if (travail / "fichiers").is_dir():
                for fichier in list((travail / "fichiers").iterdir()):
                    fichier.rename(medias / fichier.name)
        except (Exception, KeyboardInterrupt) as e:
            raise RestaurationInterrompue(
                _("La base est restaurée, mais pas tous les fichiers (%(erreur)s). Les fichiers d'avant ne sont pas perdus : ils sont dans %(anciens)s, ou encore à leur place dans %(medias)s. Vérifiez les droits et la place libre de ce dossier, puis relancez la même restauration.")
                % {"erreur": str(e) or type(e).__name__, "anciens": anciens, "medias": medias}
            ) from e


def effacer_restes():
    """Après une restauration complète : fichiers remplacés et restes de restaurations interrompues."""
    with _erreurs():
        for reste in sorted(Path(settings.MEDIA_ROOT).glob(f"{TEMPORAIRE}*")):  # les anciens fichiers avant l'archive qui permet de reprendre
            shutil.rmtree(reste)


def _revenir_a_neuf():
    """Comme au premier démarrage : base sans compte, aucun fichier. Seulement après `restaurer(neuve=True)`, qui part de là."""
    medias = Path(settings.MEDIA_ROOT)
    connection.close()
    _remplacer_base()
    ContentType.objects.clear_cache()
    call_command("migrate", interactive=False, verbosity=0)
    for fichier in list(medias.iterdir()):
        if not fichier.name.startswith(TEMPORAIRE):
            shutil.rmtree(fichier) if fichier.is_dir() else fichier.unlink()
    (medias / FERMEE).rmdir()
    effacer_restes()


def restaurer_instance_neuve(envoye, phrase):
    """Restaure le fichier reçu par l'assistant d'installation, l'application en marche. Réussit en entier, ou laisse l'instance comme neuve."""
    from .management.commands.restore import achever  # cette commande importe ce module

    medias, journal = Path(settings.MEDIA_ROOT), logging.getLogger(__name__)
    with restauration_unique(), _erreurs():
        if texte := restauration_inachevee():
            raise ErreurSauvegarde(texte)
        if any(not f.name.startswith((TEMPORAIRE, SUSPENDUS)) for f in medias.iterdir()):
            raise ErreurSauvegarde(_("Le dossier des fichiers envoyés n'est pas vide : il vient sans doute d'une ancienne instance. Pour ne rien perdre, restaurez depuis le serveur : docker compose run --rm app python manage.py restore"))
        with tempfile.TemporaryDirectory(prefix=TEMPORAIRE, dir=medias, ignore_cleanup_errors=True) as travail:
            # Jamais le nom envoyé tel quel : il devient un chemin, puis une commande à copier.
            trouve = NOM.search(envoye.name)
            chemin = Path(travail) / (trouve[0] if trouve else "envoyee.sauvegarde")
            with open(chemin, "wb") as cible:
                for morceau in envoye.chunks(BLOC):
                    cible.write(morceau)
            try:
                restaurer(chemin, phrase, garder=True, neuve=True)
                ContentType.objects.clear_cache()  # le processus continue avec une autre base
                achever(io.StringIO())
            except Exception as e:
                if not anciens_fichiers():  # la base n'a pas été remplacée
                    raise
                # Le genre d'erreur seulement : le détail pourrait citer des données de la sauvegarde.
                journal.error("Restauration en ligne en échec (%s) : retour à une instance neuve", type(e).__name__)
                try:
                    _revenir_a_neuf()
                except Exception as suite:
                    journal.error("Retour à une instance neuve en échec (%s) : relancer la restauration depuis le serveur", type(suite).__name__)
                    raise ErreurSauvegarde(restauration_inachevee() or _("La restauration a échoué. Consultez le journal : docker compose logs app")) from None
                raise ErreurSauvegarde(_("La restauration a échoué en cours de route (%s). L'instance est redevenue neuve : vous pouvez recommencer, ou choisir une autre sauvegarde.") % type(e).__name__) from None
        (medias / FERMEE).rmdir()
        try:
            effacer_restes()
        except ErreurSauvegarde as e:  # restauration complète ; l'administrateur verra l'alerte des sauvegardes
            journal.error("Restes de la restauration non effacés : %s", e)
