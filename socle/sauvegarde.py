"""Sauvegardes chiffrées de la base et des fichiers envoyés : dossier local ou Nextcloud (WebDAV).

Interface : `ReglageSauvegarde.charger()`, `definir_mot_de_passe()`, `verifier_destination()`, `nouvelle_phrase()`,
`sauvegarder()`, `lister()`. Tout échec prévisible lève `ErreurSauvegarde`, avec un message à montrer.

Fichier : en-tête (magie, coût scrypt, sel, aléa) puis blocs AES-GCM. La clé du fichier est dérivée de la clé de la phrase
et de l'aléa ; le nonce porte le rang du bloc et « dernier bloc » : troncature, ajout et réordonnancement sont détectés.
"""

import base64
import http.client
import io
import logging
import os
import re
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
from django.db import connection
from django.db.models import Q
from django.urls import reverse
from django.utils.timezone import localdate, localtime, now
from django.utils.translation import gettext as _

from .chiffrement import chiffrer, dechiffrer
from .emails import envoyer_compte, mail_configure
from .models import Notification, ReglageSauvegarde, Utilisateur

MAGIE = b"MUSAUV1\n"
COUT = 17  # scrypt n = 2**17 (128 Mo de mémoire)
BLOC = 1024 * 1024
ENTETE = len(MAGIE) + 1 + 16 + 16
PHRASE_MIN = 12
NOM = re.compile(r"lmp-(\d{8}-\d{6})\.sauvegarde(\.partiel)?")
TEMPORAIRE = ".restauration"  # sous-dossier de travail dans les fichiers envoyés, jamais sauvegardé


class ErreurSauvegarde(Exception):
    pass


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
            raise ErreurSauvegarde(_("Ce fichier n'est pas une sauvegarde."))
        sel, alea = self.entete[-32:-16], self.entete[-16:]
        self.aes, self.rang, self.tampon, self.fini = _aes(deriver(phrase, sel, cout), alea), 0, bytearray(), False
        self.suivant = entree.read(BLOC + 16)

    def _bloc(self):
        chiffre, self.suivant = self.suivant, self.entree.read(BLOC + 16)
        self.fini = not self.suivant
        try:
            self.tampon += self.aes.decrypt(_nonce(self.rang, self.fini), chiffre, self.entete)
        except InvalidTag:
            raise ErreurSauvegarde(_("Phrase secrète incorrecte, ou sauvegarde abîmée ou incomplète.")) from None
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


class WebDAV:
    def __init__(self, url, identifiant, mot_de_passe):
        parties = urlsplit(url)
        if parties.scheme != "https" or not parties.hostname or "@" in parties.netloc:
            raise ErreurSauvegarde(_("L'adresse doit commencer par https://, sans identifiant dedans."))
        self.url = quote(url.rstrip("/") + "/", safe=":/?&=%~!$'()*+,;@[]")  # accents et espaces ; les % déjà là restent
        self.acces = "Basic " + base64.b64encode(f"{identifiant}:{mot_de_passe}".encode()).decode()
        self.ouvreur = urllib.request.build_opener(_SansRedirection)

    def _demande(self, methode, nom="", data=None, **entetes):
        entetes = {"Authorization": self.acces, **{c.replace("_", "-"): v for c, v in entetes.items()}}
        demande = urllib.request.Request(self.url + quote(nom), data=data, headers=entetes, method=methode)
        return self.ouvreur.open(demande, timeout=60)

    def noms(self):
        with self._demande("PROPFIND", Depth="1") as reponse:
            arbre = ElementTree.fromstring(reponse.read())
        return [unquote(e.text.rstrip("/")).rsplit("/", 1)[-1] for e in arbre.iter("{DAV:}href")]

    def envoyer(self, chemin, nom):
        partiel = f"{nom}.partiel"
        try:
            with open(chemin, "rb") as source:
                self._demande("PUT", partiel, source, Content_Length=str(os.path.getsize(chemin))).close()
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


def destination(reglage):
    if reglage.destination == "local":
        return Local()
    if reglage.destination == "webdav":
        mot_de_passe = dechiffrer(reglage.mot_de_passe)
        if mot_de_passe is None:
            raise ErreurSauvegarde(_("Le mot de passe de la destination est à saisir de nouveau."))
        return WebDAV(reglage.url, reglage.identifiant, mot_de_passe)
    raise ErreurSauvegarde(_("Aucune destination de sauvegarde n'est choisie."))


def _injoignable(e):
    """Ce qui cloche chez la destination distante, en mots courants ; le détail technique reste entre parenthèses."""
    if isinstance(e, urllib.error.HTTPError):
        texte = {
            401: _("l'identifiant ou le mot de passe est refusé"),
            403: _("ce compte n'a pas le droit d'écrire dans ce dossier"),
            404: _("le dossier n'existe pas : vérifiez l'adresse"),
            409: _("le dossier n'existe pas : vérifiez l'adresse"),
            507: _("il n'y a plus de place"),
        }.get(e.code, _("le serveur a répondu par une erreur"))
        return f"{texte} (HTTP {e.code})"
    cause = getattr(e, "reason", e)
    if isinstance(cause, socket.gaierror):
        texte = _("l'adresse est introuvable : vérifiez le nom du serveur")
    elif isinstance(cause, ssl.SSLCertVerificationError):
        texte = _("son certificat de sécurité n'est pas reconnu")
    else:
        texte = _("le serveur est injoignable : vérifiez qu'il est allumé et que l'adresse est juste")
    return f"{texte} ({str(cause)[:200]})"


@contextmanager
def _erreurs():
    """Les échecs du disque, du réseau et des outils PostgreSQL deviennent des messages."""
    try:
        yield
    except (urllib.error.URLError, ConnectionError, TimeoutError, http.client.HTTPException) as e:
        raise ErreurSauvegarde(_injoignable(e)) from e
    except (OSError, ValueError, http.client.HTTPException, ElementTree.ParseError, tarfile.TarError) as e:
        raise ErreurSauvegarde(str(e)[:500]) from e
    except subprocess.CalledProcessError as e:
        raise ErreurSauvegarde(f"{e.cmd[0]} : {e.stderr.decode(errors='replace')[-400:]}") from e


def lister(reglage):
    """Noms des sauvegardes complètes, la plus récente en premier."""
    with _erreurs():
        noms = destination(reglage).noms()
    return sorted((n for n in noms if (m := NOM.fullmatch(n)) and not m[2]), reverse=True)


def verifier_destination(reglage):
    """Écrit puis efface un petit fichier : à appeler avant d'enregistrer les réglages."""
    with _erreurs(), tempfile.NamedTemporaryFile() as essai:
        cible = destination(reglage)
        essai.write(b"essai")
        essai.flush()
        cible.envoyer(essai.name, "essai-lmp.txt")
        cible.supprimer("essai-lmp.txt")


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
    return None if membre.name.startswith(f"fichiers/{TEMPORAIRE}") else membre


def _ecrire(chemin, travail, cle, sel):
    dump = travail / "base.dump"
    postgresql("pg_dump", "--format=custom", "--exclude-table-data=django_session", f"--file={dump}")
    with open(chemin, "wb") as sortie:
        chiffreur = Chiffreur(sortie, cle, sel)
        with tarfile.open(fileobj=chiffreur, mode="w|") as archive:
            archive.add(dump, "base.dump")
            if os.path.isdir(settings.MEDIA_ROOT):
                archive.add(settings.MEDIA_ROOT, "fichiers", filter=_sans_temporaires)
        chiffreur.fermer()


@contextmanager
def _verrou():
    """Une seule sauvegarde à la fois ; un verrou de plus de 6 heures vient d'un processus mort."""
    ReglageSauvegarde.charger()
    libre = Q(en_cours_depuis=None) | Q(en_cours_depuis__lt=now() - timedelta(hours=6))
    if not ReglageSauvegarde.objects.filter(libre).update(en_cours_depuis=now()):
        raise ErreurSauvegarde(_("Une sauvegarde est déjà en cours."))
    try:
        yield ReglageSauvegarde.charger()
    finally:
        ReglageSauvegarde.objects.update(en_cours_depuis=None)


def _noter_echec(message):
    """Note l'échec et prévient les administrateurs, dans l'application et par e-mail."""
    ReglageSauvegarde.objects.update(echec_le=now(), echec=message)
    logging.getLogger(__name__).error("Sauvegarde en échec : %s", message)
    administrateurs = list(Utilisateur.objects.filter(is_superuser=True, is_active=True))
    texte, lien = _("La sauvegarde a échoué : %s") % message, reverse("reglages_sauvegardes")
    # Genre vide : aucun réglage du profil ne fait taire cet avis.
    Notification.objects.envoyer(Notification(destinataire=p, texte=texte, lien=lien, genre="", importante=True) for p in administrateurs)
    if mail_configure():
        adresse = settings.URL_PUBLIQUE + lien
        for p in administrateurs:
            try:
                envoyer_compte("code", p.email, _("Sauvegarde en échec"), f"{texte}\n\n{adresse}", adresse, _("Voir les sauvegardes"))
            except OSError as e:
                logging.getLogger(__name__).error("Avis d'échec de sauvegarde non envoyé (%s)", type(e).__name__)


def _faire(reglage, cle, sel):
    """Fait et dépose une sauvegarde, note la réussite ou l'échec, renvoie son nom."""
    nom = f"lmp-{localtime():%Y%m%d-%H%M%S}.sauvegarde"
    try:
        with _erreurs(), tempfile.TemporaryDirectory() as travail:
            cible = destination(reglage)
            chemin = Path(travail) / nom
            _ecrire(chemin, Path(travail), cle, sel)
            cible.envoyer(chemin, nom)
    except ErreurSauvegarde as e:
        _noter_echec(str(e))
        raise
    ReglageSauvegarde.objects.update(reussie_le=now(), echec_le=None, echec="")
    return nom


def _purger(reglage, garder, tout=False):
    """Efface les sauvegardes trop anciennes (ou toutes) sauf `garder`, et les restes d'envois interrompus."""
    limite = localtime().replace(tzinfo=None) - timedelta(days=reglage.conservation_jours)
    hier = localtime().replace(tzinfo=None) - timedelta(days=1)
    with _erreurs():
        cible = destination(reglage)
        for nom in cible.noms():
            if nom == garder or not (m := NOM.fullmatch(nom)):
                continue
            date = datetime.strptime(m[1], "%Y%m%d-%H%M%S")
            if tout or (date < hier if m[2] else reglage.conservation_jours and date < limite):
                cible.supprimer(nom)


def _purger_et_noter(reglage, garder, tout=False):
    try:
        _purger(reglage, garder, tout)
    except ErreurSauvegarde as e:
        message = _("Sauvegarde faite, mais les anciennes n'ont pas pu être effacées : %s") % e
        _noter_echec(message)
        raise ErreurSauvegarde(message) from e


def sauvegarder():
    with _verrou() as reglage:
        cle = dechiffrer(reglage.cle)
        if not cle:
            raise ErreurSauvegarde(_("La phrase secrète est à définir."))
        nom = _faire(reglage, bytes.fromhex(cle), bytes.fromhex(reglage.sel))
        _purger_et_noter(reglage, nom)
        return nom


def nouvelle_phrase(phrase):
    """Sauvegarde avec la nouvelle phrase ; réussie, elle est installée et les anciennes sauvegardes sont effacées.
    En échec, rien ne change."""
    if len(phrase.strip()) < PHRASE_MIN:
        raise ErreurSauvegarde(_("La phrase secrète doit faire au moins %d caractères.") % PHRASE_MIN)
    sel = os.urandom(16)
    cle = deriver(phrase, sel)
    with _verrou() as reglage:
        # installée avant le dump : la base sauvegardée doit porter la nouvelle clé, pas l'abandonnée
        ancienne = {"sel": reglage.sel, "cle": reglage.cle}
        ReglageSauvegarde.objects.update(sel=sel.hex(), cle=chiffrer(cle.hex()))
        try:
            nom = _faire(reglage, cle, sel)
        except BaseException:
            ReglageSauvegarde.objects.update(**ancienne)
            raise
        _purger_et_noter(reglage, nom, tout=True)
        return nom


def est_due(reglage):
    if not (reglage.destination and reglage.cle):
        return False
    return not reglage.reussie_le or (localdate() - localdate(reglage.reussie_le)).days >= reglage.frequence_jours


def lancer(*options, phrase=None):
    """Dans un processus à part : la page demandée n'attend pas, et gunicorn ne l'interrompt pas.
    La phrase passe par l'entrée standard : ni dans les arguments, ni sur le disque."""
    processus = subprocess.Popen(
        [sys.executable, str(settings.BASE_DIR / "manage.py"), "sauvegarder", *options],
        stdin=subprocess.PIPE if phrase else subprocess.DEVNULL, start_new_session=True,
    )
    if phrase:
        processus.stdin.write(phrase.encode())
        processus.stdin.close()


def lancer_si_due():
    reglage = ReglageSauvegarde.objects.first()
    if reglage and est_due(reglage):
        lancer("--si-due")


def en_cours(reglage):
    return bool(reglage.en_cours_depuis and reglage.en_cours_depuis > now() - timedelta(hours=6))


def alerte(reglage):
    """Ce qu'un administrateur doit savoir, ou None."""
    if not (reglage and reglage.destination and reglage.cle):
        return _("Les sauvegardes ne sont pas configurées.")
    if reglage.echec_le:
        return _("La dernière sauvegarde a échoué.")
    # Un jour de marge : la sauvegarde part à la première visite du jour.
    if reglage.reussie_le and (localdate() - localdate(reglage.reussie_le)).days > reglage.frequence_jours + 1:
        return _("La dernière sauvegarde réussie est trop ancienne.")
    return None


# Restauration


def restaurer(chemin, phrase):
    """Remplace la base et les fichiers. Tout est déchiffré et vérifié avant de toucher à quoi que ce soit."""
    medias = Path(settings.MEDIA_ROOT)
    with _erreurs(), tempfile.TemporaryDirectory(prefix=TEMPORAIRE, dir=medias) as travail:
        travail = Path(travail)
        with open(chemin, "rb") as source:
            clair = Dechiffreur(source, phrase)
            with tarfile.open(fileobj=clair, mode="r|") as archive:
                archive.extractall(travail, filter="data")
            while clair.read():  # jusqu'au dernier bloc : une fin coupée doit se voir
                pass
        sql = travail / "base.sql"
        postgresql("pg_restore", "--no-owner", "--no-privileges", f"--file={sql}", str(travail / "base.dump"))
        connection.close()
        # Une seule transaction : un échec laisse la base telle quelle.
        postgresql(
            "psql", "--no-psqlrc", "--quiet", "--single-transaction", "--set=ON_ERROR_STOP=1",
            "--command=DROP SCHEMA public CASCADE", "--command=CREATE SCHEMA public", f"--file={sql}",
            PGOPTIONS="-c lock_timeout=30s",
        )
        for ancien in medias.iterdir():
            if not ancien.name.startswith(TEMPORAIRE):
                shutil.rmtree(ancien) if ancien.is_dir() and not ancien.is_symlink() else ancien.unlink()
        if (travail / "fichiers").is_dir():
            for fichier in (travail / "fichiers").iterdir():
                fichier.rename(medias / fichier.name)
