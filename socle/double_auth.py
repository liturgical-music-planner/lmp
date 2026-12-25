"""Double authentification : code envoyé par e-mail et/ou application (TOTP, RFC 6238), codes de secours, appareils mémorisés.

Un compte a l'un des moyens, ou les deux : un seul code suffit à la connexion. Un moyen non actif ne s'accepte jamais.

Secrets et codes n'apparaissent ni au journal ni dans les logs : `SecondFacteur.journal_sans`, et jamais dans un détail de ligne.
"""

import base64
import hmac
import logging
import secrets
import struct
import time
from datetime import timedelta
from hashlib import sha1
from urllib.parse import quote

import segno
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse
from django.utils.crypto import salted_hmac
from django.utils.safestring import mark_safe
from django.utils.timezone import now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import override

from .chiffrement import dechiffrer
from .droits import journaliser
from .emails import envoyer_compte, mail_configure
from .forms import BLOCAGE, ESSAIS_MAX
from .langues import langue_de
from .models import Instance, Journal, SecondFacteur, Utilisateur

DUREE = 10 * 60  # validité d'une attente et d'un code envoyé
APPAREIL = timedelta(days=30)
DELAI = timedelta(days=14)
PLAFOND_JOUR, JOUR = 30, 24 * 60 * 60  # codes refusés par compte
PERMISES = {"double_auth", "double_auth_activer", "double_auth_confirmer", "deconnexion", "logo", "icone"}  # une fois le délai passé
LETTRES = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sans I, L, O, 0, 1
EMAIL, APPLICATION = SecondFacteur.Moyen.EMAIL, SecondFacteur.Moyen.APPLICATION


def totp(secret, pas):
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", pas), sha1).digest()
    debut = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[debut : debut + 4])[0] & 0x7FFFFFFF) % 10**6:06d}"


def empreinte(valeur, cle=None):
    return salted_hmac("socle.double_auth", valeur, secret=cle, algorithm="sha256").hexdigest()


def code_courant(secret, instant=None):
    return totp(secret, int(instant or time.time()) // 30)


def pas_valide(secret, code, apres=0):
    """Pas TOTP (fenêtre de ±1) dont c'est le code et postérieur à `apres` : un pas déjà accepté ne sert plus."""
    pas, trouve = int(time.time()) // 30, None
    for p in (pas - 1, pas, pas + 1):
        if hmac.compare_digest(totp(secret, p), code) and p > apres:
            trouve = p
    return trouve


def totp_accepte(sf, code):
    """`sf` est verrouillé par l'appelant."""
    if (secret := dechiffrer(sf.secret)) is None:  # refus : le moyen reste exigé
        logging.getLogger(__name__).error("Secret TOTP indéchiffrable (compte %s) : CLE_SECRETE a-t-elle changé ?", sf.utilisateur_id)
        return False
    if pas := pas_valide(secret, code, sf.dernier_pas):
        sf.dernier_pas = pas
        sf.save(update_fields=["dernier_pas"])
    return bool(pas)


def secret_neuf():
    return base64.b32encode(secrets.token_bytes(20)).decode()


def code_email():
    return f"{secrets.randbelow(10**6):06d}"


def secours_neufs():
    """Dix codes (12 caractères, 59 bits) : les clairs pour l'affichage unique, les empreintes pour la base."""
    clairs = ["".join(secrets.choice(LETTRES) for _i in range(12)) for _j in range(10)]
    return [f"{c[:4]}-{c[4:8]}-{c[8:]}" for c in clairs], [empreinte(c) for c in clairs]


def six_chiffres(code):
    return len(code) == 6 and code.isascii() and code.isdigit()


def normaliser(texte):
    return "".join(c for c in texte.upper() if c.isalnum())


def qr(adresse):
    return mark_safe(segno.make(adresse, error="m").svg_inline(border=2, light="#fff", omitsize=True))


def adresse_application(compte, secret):
    nom = quote(Instance.objects.get().nom)
    return f"otpauth://totp/{nom}:{quote(compte.email)}?secret={secret}&issuer={nom}"


# Limite d'essais par compte, comme `ConnexionForm`, partagée entre toutes les sessions.
# Pour le second facteur s'ajoute un plafond sur 24 h : sans lui, un code se devine en quelques semaines.


def bloque(cle):
    """Le motif à afficher si les essais sont bloqués, sinon une chaîne vide."""
    if cache.get(f"{cle}:jour_bloque"):
        return _("Trop de codes refusés : la vérification est bloquée pendant 24 heures. Si ce n'est pas vous, changez de mot de passe avec « Mot de passe oublié ».")
    if cache.get(cle, 0) >= ESSAIS_MAX:
        return _("Trop d'essais. Réessayez dans quelques minutes.")
    return ""


def echec(cle, compte):
    cache.add(cle, 0, BLOCAGE)
    atteint = cache.incr(cle) == ESSAIS_MAX
    if atteint:
        detail = _("%d codes ou mots de passe refusés de suite") % ESSAIS_MAX
        journaliser(compte, gettext_lazy("Double authentification bloquée quelques minutes"), compte, detail, Journal.Niveau.WARNING)
    if cle != cle_essais(compte):  # mot de passe redemandé à une personne connectée
        return
    # shortcut: fenêtre fixe (jusqu'à 58 essais à cheval sur deux fenêtres) et compteurs en mémoire, perdus au redémarrage ; les mettre en base si cela ne suffit plus.
    cache.add(f"{cle}:jour", 0, JOUR)
    if cache.incr(f"{cle}:jour") == PLAFOND_JOUR:
        cache.set(f"{cle}:jour_bloque", True, JOUR)
        detail = _("%d codes refusés en 24 heures") % PLAFOND_JOUR
        journaliser(compte, gettext_lazy("Double authentification bloquée 24 heures"), compte, detail, Journal.Niveau.WARNING)
        atteint = True
    if atteint and cache.add(f"{cle}:averti", True, JOUR):
        avertir(compte, gettext_lazy("Plusieurs codes de vérification faux ont été saisis pour votre compte : la vérification est bloquée un moment."), gettext_lazy("Essais refusés sur votre compte"))


def cle_essais(compte, objet="code"):
    # L'empreinte du mot de passe dans la clé : en changer (lien reçu par e-mail) lève le blocage du second facteur.
    suite = f":{empreinte(compte.password)}" if objet == "code" else ""
    return f"double_{objet}:{compte.pk}{suite}"


def lever(compte):
    cle = cle_essais(compte)
    cache.delete_many([cle, f"{cle}:jour", f"{cle}:jour_bloque", f"{cle}:averti"])


class SeulMotDePasse:
    """N'écrit que le mot de passe : un compte lu avant un changement de droits ou d'état ne les ramène pas."""

    def save(self, commit=True):
        self.user.set_password(self.cleaned_data["new_password1"])
        if commit:
            self.user.save(update_fields=["password"])
        return self.user


class ChoixForm(SeulMotDePasse, SetPasswordForm):
    pass


class ChangementForm(SeulMotDePasse, PasswordChangeForm):
    """Même limite d'essais que les autres pages qui redemandent le mot de passe actuel."""

    def clean_old_password(self):
        cle = cle_essais(self.user, "mdp")
        if bloque(cle):
            raise ValidationError(_("Trop d'essais. Réessayez dans quelques minutes."))
        try:
            ancien = super().clean_old_password()
        except ValidationError:
            echec(cle, self.user)
            raise
        cache.delete(cle)
        return ancien


# E-mail


def envoyer_code(request, compte, etat, manuel=False):
    """Envoie un code ; `etat` (dict de session) retient son empreinte. Renvoie vrai si le code est parti."""
    if manuel and time.time() - etat.get("envoi", 0) < 60:
        messages.error(request, _("Un code vient d'être envoyé : attendez une minute avant d'en demander un autre."))
    elif not mail_configure():
        messages.error(request, _("Cette instance n'envoie pas d'e-mails."))
    elif cache.get(cle := f"double_envois:{compte.pk}", 0) >= 5:
        messages.error(request, _("Trop de codes demandés. Réessayez dans quelques minutes."))
    else:
        code = code_email()
        page = "double_auth_confirmer" if "moyen" in etat else "verification"  # activation, ou connexion
        lien = f"{settings.URL_PUBLIQUE}{reverse(page)}?code={code}"
        with override(langue_de(compte)):
            corps = _("Bonjour,\n\nVotre code de vérification : %(code)s\n\nOu ouvrez ce lien dans le navigateur où vous êtes connecté, puis cliquez sur le bouton :\n%(lien)s\n\nIl est valable 10 minutes. Si vous n'êtes pas à l'origine de cette demande, changez de mot de passe.")
        try:
            with override(langue_de(compte)):
                envoyer_compte("code", compte.email, _("Votre code de vérification"), corps % {"code": code, "lien": lien}, lien, _("Ouvrir la vérification"))
        except OSError:  # comprend les erreurs SMTP
            messages.error(request, _("L'envoi a échoué. Réessayez."))
            return False
        cache.add(cle, 0, BLOCAGE)
        cache.incr(cle)
        etat["code"] = {"h": empreinte(f"{compte.pk}:{code}"), "t": time.time()}
        etat["envoi"] = time.time()
        messages.success(request, _("Un code vient d'être envoyé par e-mail."))
        return True
    return False


def code_email_juste(compte, etat, code):
    cle = etat.get("code")
    if cle and time.time() - cle["t"] <= DUREE and hmac.compare_digest(cle["h"], empreinte(f"{compte.pk}:{code}")):
        etat.pop("code")  # un seul usage
        return True
    return False


def controler(compte, sf, etat, code):
    """Consomme le code s'il est juste : « code », « secours » ou rien. `sf` est verrouillé (select_for_update)."""
    code = normaliser(code)
    if six_chiffres(code):
        juste = sf.application and totp_accepte(sf, code) or sf.email and code_email_juste(compte, etat, code)
        return "code" if juste else None
    cherches = [empreinte(code, cle) for cle in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)]
    for e in sf.secours:
        if any(hmac.compare_digest(e, c) for c in cherches):
            sf.secours = [x for x in sf.secours if x != e]
            sf.save(update_fields=["secours"])
            return "secours"


# Connexion


def attendre(request, compte, suivant):
    """Mot de passe juste, second facteur à fournir : personne n'est connecté tant que la vérification n'est pas faite."""
    if motif := bloque(cle_essais(compte)):
        return refuser(request, motif)
    etat = {"pk": compte.pk, "hash": compte.get_session_auth_hash(), "t": time.time(), "next": suivant}
    if not compte.second_facteur.application:  # avec l'application, le code par e-mail se demande par un bouton
        envoyer_code(request, compte, etat)
    request.session["double_auth"] = etat
    return redirect("verification")


def refuser(request, motif):
    """Compte bloqué : l'attente est abandonnée, sans envoyer de code."""
    request.session.pop("double_auth", None)
    messages.error(request, motif)
    return redirect("connexion")


def requis(request, compte):
    sf = SecondFacteur.objects.filter(utilisateur=compte).first()
    return bool(sf) and not appareil_connu(request, compte, sf)


def nom_cookie(compte):
    return f"appareil_{compte.pk}"


def marque(compte, sf):
    return empreinte(f"appareil:{compte.pk}:{sf.jeton}:{compte.get_session_auth_hash()}")


def appareil_connu(request, compte, sf):
    try:
        valeur = signing.loads(request.COOKIES.get(nom_cookie(compte), ""), salt="socle.appareil", max_age=APPAREIL.total_seconds())
    except signing.BadSignature:
        return False
    return isinstance(valeur, str) and hmac.compare_digest(valeur, marque(compte, sf))


def memoriser(reponse, compte, sf):
    reponse.set_cookie(
        nom_cookie(compte),
        signing.dumps(marque(compte, sf), salt="socle.appareil"),
        max_age=int(APPAREIL.total_seconds()),
        httponly=True,
        samesite="Lax",
        secure=settings.SESSION_COOKIE_SECURE,
    )


# Avertissements et sessions


def avertir(compte, evenement, sujet=None, adresse=""):
    """Prévient la personne par e-mail, une fois la transaction validée. Ni code ni secret ; un échec d'envoi ne bloque rien.

    `adresse` : au lieu de celle du compte (l'ancienne, quand elle vient de changer).
    """
    if not mail_configure():
        return
    adresse, langue = adresse or compte.email, langue_de(compte)

    def envoyer():
        try:
            with override(langue):
                corps = _("Bonjour,\n\n%s\n\nSi ce n'est pas vous, changez de mot de passe sans attendre et prévenez un responsable.") % evenement
                envoyer_compte("avertissement", adresse, str(sujet or _("Changement de votre double authentification")), corps)
        except OSError:  # comprend les erreurs SMTP
            logging.getLogger(__name__).error("Avertissement de sécurité non envoyé (compte %s)", compte.pk)

    transaction.on_commit(envoyer)


def fermer_autres_sessions(request):
    """Change l'empreinte de session du compte : seules les autres sessions (et les appareils mémorisés) tombent."""
    request.user.jeton_session = secrets.token_hex(16)
    request.user.save(update_fields=["jeton_session"])
    update_session_auth_hash(request, request.user)


# Obligation


def exige(compte, mode):
    return mode == "tous" or mode == "administrateurs" and compte.is_superuser


def en_regle(compte, mode, email, application):
    """Une seule règle pour le rappel, le retrait et l'affichage. Un administrateur sous obligation doit avoir l'application : l'e-mail seul ne suffit pas."""
    if not exige(compte, mode):
        return True
    return application if compte.is_superuser else email or application


def limite_obligation(compte):
    """Quand ce compte, pas encore en règle, sera bloqué ; None s'il est en règle. Fait partir ou efface son délai."""
    mode = Instance.objects.values_list("double_auth", flat=True).get()
    sf = SecondFacteur.objects.filter(utilisateur=compte).first()
    concerne = not en_regle(compte, mode, bool(sf and sf.email), bool(sf and sf.application))
    if concerne != bool(compte.double_auth_depuis):
        compte.double_auth_depuis = now() if concerne else None
        Utilisateur.objects.filter(pk=compte.pk).update(double_auth_depuis=compte.double_auth_depuis)
    return compte.double_auth_depuis + DELAI if concerne else None


class ObligationMiddleware:
    """Rappel pendant 14 jours (`request.double_auth_limite`), puis renvoi vers l'activation."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == "POST":
            try:
                request.POST  # le corps d'abord : un client lent ne garde pas un compte lu avant ses droits à jour
            except OSError:  # corps interrompu : la vue s'en charge, comme avant
                pass
        compte = request.user
        if compte.is_authenticated:
            if limite := limite_obligation(compte):
                request.double_auth_limite = limite
                try:
                    page = resolve(request.path_info).url_name or ""
                except Resolver404:
                    page = ""
                if now() >= request.double_auth_limite and page not in PERMISES:
                    return redirect("double_auth_activer")
        return self.get_response(request)


class IdentiteMiddleware:
    """Un compte sans nom ou prénom, ou avec l'ancienne valeur par défaut, doit les compléter avant tout le reste."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        compte = request.user
        if compte.is_authenticated and any(not v.strip() or v.strip().casefold() in ("nom", "prénom") for v in (compte.nom, compte.prenom)):
            try:
                page = resolve(request.path_info).url_name or ""
            except Resolver404:
                page = ""
            if page not in PERMISES | {"identite"}:
                return redirect(f"{reverse('identite')}?next={quote(request.get_full_path())}")
        return self.get_response(request)
