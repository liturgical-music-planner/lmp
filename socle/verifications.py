"""Réglages › Vue d'ensemble, réservée aux administrateurs : avertissements de sécurité et de configuration.

L'affichage ne fait aucun appel réseau ; les envois ne s'essaient que sur demande.
"""

import os
import re
import shutil
import subprocess
from functools import wraps
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import sauvegarde, versions
from .droits import journaliser
from .emails import envoyer_compte, mail_configure
from .models import EmplacementSauvegarde, Instance, ReglageEmail, ReglageSauvegarde, Utilisateur
from .views import ESSAIS_EMAIL_DUREE, ESSAIS_EMAIL_MAX, onglets_reglages

DOCUMENTATION = f"https://docs.liturgicalmusicplanner.org/{settings.VERSION}/verifications"  # une page par clé : docs/verifications/ ; vide : aucun lien
ERREUR, AVERTISSEMENT, INFO = "erreur", "avertissement", "info"
ESPACE_MINIMUM = 10**9


def _r(cle, gravite, titre, explication, lien=""):
    return {"cle": cle, "gravite": gravite, "titre": titre, "explication": explication, "lien": reverse(lien) if lien else ""}


def _configuration(request):
    if settings.DEBUG:
        yield _r("debug", ERREUR, _("Mode de débogage actif"), _("Les pages d'erreur montrent le code et les réglages. La variable d'environnement DEBUG vaut 1. Le compose.yaml fourni ne la transmet pas : l'écrire dans .env ne suffit pas. Retirez-la là où elle a été ajoutée (compose.yaml modifié, compose.override.yaml ou environnement qui lance l'application), puis redémarrez."))
    if len(settings.SECRET_KEY) < 50:
        yield _r("cle-secrete", ERREUR, _("Clé secrète trop courte"), _("CLE_SECRETE doit compter au moins 50 caractères. La changer déconnecte tout le monde et rend illisibles les secrets enregistrés (double authentification, mots de passe des sauvegardes et du serveur d'e-mails) : prévoyez de les ressaisir."))
    if len(connection.settings_dict["PASSWORD"] or "") < 16:
        yield _r("mot-de-passe-base", AVERTISSEMENT, _("Mot de passe de la base trop court"), _("Choisissez au moins 16 caractères : changez-le dans PostgreSQL (ALTER USER), puis BASE_MDP dans .env, et redémarrez."))


def _adresse(request):
    url = urlsplit(settings.URL_PUBLIQUE)
    https = url.scheme == "https"
    if url.hostname in ("localhost", "127.0.0.1"):
        yield _r("url-locale", AVERTISSEMENT, _("Adresse publique restée locale"), _("Les liens des e-mails et les QR codes ne marcheront pas ailleurs que sur le serveur. Mettez l'adresse du site dans URL_PUBLIQUE (.env) puis redémarrez."))
    else:
        if not https:
            yield _r("http", ERREUR, _("Site servi sans chiffrement (http)"), _("Mots de passe et données circulent en clair. Mettez en place HTTPS, puis une adresse en https dans URL_PUBLIQUE (.env)."))
        if request.get_host().lower() != url.netloc.lower():
            yield _r("hote-different", AVERTISSEMENT, _("Adresse différente de l'adresse publique"), _("Vous consultez %(hote)s, mais URL_PUBLIQUE vaut %(url)s : les liens des e-mails et les QR codes mènent à cette dernière. Corrigez URL_PUBLIQUE si elle est fausse.") % {"hote": request.get_host(), "url": settings.URL_PUBLIQUE})
    if https and not request.is_secure():
        yield _r("proxy-https", ERREUR, _("HTTPS non reconnu"), _("URL_PUBLIQUE est en https mais la requête arrive en http. Le proxy doit transmettre l'en-tête X-Forwarded-Proto."))
    if not settings.CSP_BLOQUANTE:
        yield _r("csp", AVERTISSEMENT, _("Politique de sécurité du contenu non bloquante"), _("Les contenus interdits sont signalés mais pas bloqués. Retirez CSP=signaler de .env puis redémarrez."))


def _proxys(request):
    chaine = request.META.get("HTTP_X_FORWARDED_FOR", "")
    recus, regles = len(chaine.split(",")) if chaine else 0, settings.PROXYS_DE_CONFIANCE
    if recus and not regles:
        texte = _("Un proxy est présent mais PROXYS_DE_CONFIANCE vaut 0 : tous les visiteurs partagent la même limite d'essais. Indiquez le nombre de proxys dans .env.")
    elif recus > regles:
        texte = _("La requête a traversé %(recus)s proxys pour %(regles)s réglé(s) : augmentez PROXYS_DE_CONFIANCE dans .env.") % {"recus": recus, "regles": regles}
    elif regles and not recus:
        texte = _("PROXYS_DE_CONFIANCE attend un proxy, mais la requête n'a pas d'en-tête X-Forwarded-For. Faites-le transmettre par le proxy, ou mettez 0 s'il n'y en a pas.")
    else:
        return
    yield _r("proxys", AVERTISSEMENT, _("Nombre de proxys incohérent"), texte)


def _courriels(request):
    reglage = ReglageEmail.charger()
    if not reglage.configure:
        yield _r("smtp", AVERTISSEMENT, _("Aucun serveur d'e-mails"), _("Ni liens d'accès, ni mot de passe oublié, ni avis. Renseignez le serveur d'e-mails dans les Réglages."), "reglages_serveur_email")
    else:
        if reglage.illisible:
            yield _r("smtp-mot-de-passe", ERREUR, _("Mot de passe du serveur d'e-mails illisible"), _("La clé secrète a changé depuis son enregistrement : les e-mails risquent de ne plus partir. Ressaisissez-le dans les Réglages."), "reglages_serveur_email")
        if reglage.adresse_expediteur == ReglageEmail.SANS_EXPEDITEUR:
            yield _r("expediteur", AVERTISSEMENT, _("Adresse d'expéditeur non réglée"), _("Les e-mails partent de webmaster@localhost et risquent d'être refusés. Renseignez l'expéditeur dans les Réglages."), "reglages_serveur_email")
    if os.environ.get("SMTP_MDP") and not settings.DEMO and ReglageEmail.objects.exists():
        yield _r("smtp-env", AVERTISSEMENT, _("Mot de passe d'e-mails encore dans le fichier .env"), _("Les variables SMTP_* ont été reprises dans les Réglages et ne servent plus. Retirez-les du fichier .env, puis lancez docker compose up -d."), "reglages_serveur_email")
    if Instance.objects.get().copie_debug:
        yield _r("copie-debug", AVERTISSEMENT, _("Copie de débogage des e-mails active"), _("Une adresse reçoit en copie cachée les e-mails d'orgue. Videz le réglage une fois le problème résolu."), "reglages_general")


def _comptes(request):
    if Instance.objects.get().double_auth == "personne":
        yield _r("double-auth-facultative", AVERTISSEMENT, _("Double authentification non obligatoire"), _("Exigez-la au moins des administrateurs."), "reglages_general")
    admins = Utilisateur.objects.filter(is_superuser=True, is_active=True)
    sans = admins.exclude(second_facteur__secret__gt="").count()
    if sans:
        yield _r("admin-sans-application", AVERTISSEMENT, _("Administrateur sans application de double authentification"), _("%(n)s compte(s) administrateur concerné(s). Chacun l'active depuis son profil.") % {"n": sans}, "double_auth")
    if admins.count() == 1:
        yield _r("administrateur-unique", INFO, _("Un seul administrateur"), _("S'il perd son accès, il faudra intervenir sur le serveur. Nommez-en un second."), "utilisateurs")


def _sauvegardes(request):
    reglage = ReglageSauvegarde.objects.first()
    alerte = sauvegarde.alerte(reglage)
    if alerte:
        yield _r("sauvegardes", AVERTISSEMENT, alerte, _("Voir l'écran des sauvegardes."), "reglages_sauvegardes")
    if EmplacementSauvegarde.objects.filter(mode="local").exists():
        yield _r("sauvegarde-locale", INFO, _("Sauvegardes sur le serveur lui-même"), _("Elles ne protègent pas d'une panne du serveur. Ajoutez un emplacement sur un autre serveur, ou copiez le dossier ailleurs."), "reglages_sauvegardes")
        if not os.access(settings.DOSSIER_SAUVEGARDES, os.W_OK):
            yield _r("dossier-sauvegardes", ERREUR, _("Dossier des sauvegardes non inscriptible"), _("Vérifiez qu'il existe et appartient à l'utilisateur de l'application."), "reglages_sauvegardes")


def _pg_dump(request):
    try:
        sortie = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True, timeout=5, check=True).stdout
        version = int(re.search(r"\) (\d+)", sortie)[1])
    except (OSError, subprocess.SubprocessError, TypeError):
        version = 0
    serveur = connection.pg_version // 10000
    if version < serveur:
        yield _r("pg-dump", ERREUR, _("pg_dump absent ou trop ancien"), _("La base est en PostgreSQL %(n)s : sans pg_dump de cette version au moins, pas de sauvegarde. Mettez à jour l'image de l'application.") % {"n": serveur})


def _serveur(request):
    executeur = MigrationExecutor(connection)
    if executeur.migration_plan(executeur.loader.graph.leaf_nodes()):
        yield _r("migrations", ERREUR, _("Base de données pas à jour"), _("Des migrations ne sont pas appliquées : lancez « python manage.py migrate » ou redémarrez l'application."))
    if not os.access(settings.MEDIA_ROOT, os.W_OK):
        yield _r("fichiers", ERREUR, _("Dossier des fichiers non inscriptible"), _("Aucun envoi de fichier ne marchera. Vérifiez que le dossier existe et appartient à l'utilisateur de l'application."))
    elif shutil.disk_usage(settings.MEDIA_ROOT).free < ESPACE_MINIMUM:
        yield _r("espace-disque", AVERTISSEMENT, _("Moins de 1 Go libre"), _("Libérez de la place ou agrandissez le disque."))


def _donnees(request):
    # Les pages légales ont un texte d'origine : un champ vide n'est pas signalé.
    if not Instance.objects.get().apercu_valide_le:
        yield _r("effacement-donnees", AVERTISSEMENT, _("Effacement automatique des données non activé"), _("Les données dépassant leur durée de conservation sont gardées. Réglez les durées puis activez l'effacement."), "reglages_donnees")


CONTROLES = (_configuration, _adresse, _proxys, _courriels, _comptes, _sauvegardes, _pg_dump, _serveur, _donnees)


def controler(request):
    """Ce qui pose problème, le plus grave d'abord."""
    trouves = [r for controle in CONTROLES for r in controle(request)]
    for r in trouves:
        r["documentation"] = f"{DOCUMENTATION}/{r['cle']}.html" if DOCUMENTATION else ""
    return sorted(trouves, key=lambda r: (ERREUR, AVERTISSEMENT, INFO).index(r["gravite"]))


def administrateur(vue):
    @wraps(vue)
    def enveloppe(request):
        if not request.user.is_superuser:
            raise PermissionDenied
        return vue(request)

    return enveloppe


@never_cache
@administrateur
def page(request):
    onglets = onglets_reglages(request.user, "verifications")
    return render(request, "socle/verifications.html", {"onglets": onglets, "resultats": controler(request), "version": versions.etat()})


@require_POST
@administrateur
def actualiser(request):
    """Les contrôles se refont à chaque affichage ; seule la recherche d'une nouvelle version attend sinon le lendemain."""
    if cache.add("versions_actualisees", 1, 60):  # au plus un appel à GitHub par minute
        versions.verifier(forcer=True)
    messages.success(request, _("Avertissements actualisés."))
    return redirect("reglages_verifications")


@require_POST
@administrateur
def tester(request):
    """Un e-mail d'essai à l'administrateur connecté et un petit fichier à chaque emplacement de sauvegarde."""
    cle = f"essai_envois:{request.user.pk}"
    cache.add(cle, 0, ESSAIS_EMAIL_DUREE)
    if cache.incr(cle) > ESSAIS_EMAIL_MAX:
        messages.error(request, _("Trop d'essais envoyés. Réessayez dans quelques minutes."))
        return redirect("reglages_verifications")
    emplacements = EmplacementSauvegarde.objects.all()
    if not (mail_configure() or emplacements):
        messages.warning(request, _("Rien à tester : ni serveur d'e-mails, ni destination de sauvegarde."))
        return redirect("reglages_verifications")
    journaliser(request.user, gettext_lazy("Envois testés"), "")
    if mail_configure():
        try:
            envoyer_compte("code", request.user.email, _("E-mail d'essai"), _("Cet e-mail confirme que l'envoi fonctionne."))
        except OSError as e:  # comprend les erreurs SMTP
            messages.error(request, _("E-mail : échec (%s).") % f"{type(e).__name__} : {e}"[:300])
        else:
            messages.success(request, _("E-mail : essai envoyé à votre adresse."))
    if emplacements and (texte := sauvegarde.suspension()):  # l'essai écrirait chez la vraie instance
        messages.warning(request, _("Emplacements non testés. %s") % texte)
        emplacements = []
    for emplacement in emplacements:
        try:
            sauvegarde.verifier_destination(emplacement)
        except sauvegarde.ErreurSauvegarde as e:
            messages.error(request, _("Sauvegardes (%(lieu)s) : destination inaccessible, %(erreur)s.") % {"lieu": emplacement, "erreur": e})
        else:
            messages.success(request, _("Sauvegardes (%s) : la destination répond.") % emplacement)
    return redirect("reglages_verifications")
