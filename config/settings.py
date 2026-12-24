"""Réglages Django. Tout ce qui dépend de l'instance vient de l'environnement (.env)."""

import hmac
from os import environ
from pathlib import Path
from sys import argv, exit
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
VERSION = "0.2"  # x.y de l'image de compose.yaml : les liens vers la documentation en découlent

SECRET_KEY = environ.get("CLE_SECRETE") or exit(
    "La variable CLE_SECRETE est vide ou absente. Renseignez-la dans le fichier .env, à côté de compose.yaml "
    "(sur une instance déjà en service, reprenez l'ancienne valeur), puis lancez : docker compose up -d"
)
# Jeton de l'assistant de premier lancement (socle/vues_installation.py) : du .env, sinon tiré de la clé secrète,
# donc le même pour tous les processus et après un redémarrage, sans rien écrire.
JETON_DU_ENV = bool(environ.get("JETON_INSTALLATION", "").strip())
JETON_INSTALLATION = environ.get("JETON_INSTALLATION", "").strip() or hmac.new(SECRET_KEY.encode(), b"installation", "sha256").hexdigest()[:24]
DEBUG = environ.get("DEBUG") == "1"
# Site de démonstration public : consultation seulement (socle/demo.py).
DEMO = environ.get("DEMO") == "1"
# Les tests n'interrogent jamais AELF (planning/aelf.py).
AELF_COUPE = argv[1:2] == ["test"]
GITHUB_COUPE = AELF_COUPE  # de même pour GitHub (socle/versions.py)

URL_PUBLIQUE = environ.get("URL_PUBLIQUE", "http://localhost:8000").rstrip("/")
_url = urlsplit(URL_PUBLIQUE)
ALLOWED_HOSTS = [_url.hostname]  # seul ce domaine est servi (400 sinon), y compris pour localhost
CSRF_TRUSTED_ORIGINS = [URL_PUBLIQUE]
if _url.scheme == "https":
    # Le HTTPS est assuré par le proxy placé devant l'application.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
    # Éteints par défaut : le proxy s'en charge souvent. HSTS est une durée en secondes, gardée par les navigateurs.
    SECURE_HSTS_SECONDS = int(environ.get("HSTS") or 0)
    SECURE_SSL_REDIRECT = environ.get("REDIRIGER_HTTPS") == "1"

# Nombre de proxys placés devant l'application : eux seuls sont crus sur l'adresse du visiteur (X-Forwarded-For).
# Par défaut : un en HTTPS (celui fourni, ou le vôtre), aucun sinon.
PROXYS_DE_CONFIANCE = int(environ.get("PROXYS_DE_CONFIANCE") or _url.scheme == "https")

# La politique de contenu bloque par défaut. CSP=signaler la réduit à un signalement (console du navigateur) si un écran est cassé.
CSP_BLOQUANTE = environ.get("CSP") != "signaler"

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "socle",
    "planning",
    "repertoire",
    "orgues",
    "assistants",
    "oauth2_provider",
]
# Applications dont les permissions sont proposées dans l'écran des droits.
MODULES = ["socle", "planning", "repertoire", "orgues", "assistants"]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "socle.entetes.politique_de_contenu",
    "socle.entetes.pages_d_erreur",
    "socle.entetes.hote_attendu",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "socle.vues_installation.fermee_pendant_restauration",  # avant tout ce qui lit la base
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "socle.demo.consultation_seulement",
    "socle.fuseau.activer_fuseau",
    "socle.vues_installation.renvoi",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "socle.langues.choisir_langue",
    "django.contrib.auth.middleware.LoginRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "socle.double_auth.ObligationMiddleware",
    "socle.double_auth.IdentiteMiddleware",
    "socle.donnees.AccordMiddleware",
    "socle.journal.ActeurMiddleware",
    "planning.langues.une_lecture_par_page",
    "planning.rappels.RappelsMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "socle.envois.suite_des_envois",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "socle.contexte.instance",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": environ.get("BASE_HOTE", "base"),
        "NAME": environ.get("BASE_NOM", "lmp"),
        "USER": environ.get("BASE_UTILISATEUR", "lmp"),
        "PASSWORD": environ.get("BASE_MDP", ""),
        "ATOMIC_REQUESTS": True,
    }
}
# Compteurs d'essais (connexion, codes) : les 300 entrées par défaut se videraient avec autant d'emails inventés.
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "OPTIONS": {"MAX_ENTRIES": 100_000}}
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "socle.Utilisateur"
SESSION_ENGINE = "socle.sessions"
SILENCED_SYSTEM_CHECKS = ["auth.W004"]  # email unique grâce à la contrainte « email_unique »
AUTHENTICATION_BACKENDS = ["socle.droits.DroitsBackend"]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{nom}"}
    for nom in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]
AUTH_PASSWORD_VALIDATORS[1]["OPTIONS"] = {"min_length": 10}
LOGIN_URL = "connexion"
LOGIN_REDIRECT_URL = "accueil"
LOGOUT_REDIRECT_URL = "connexion"
PASSWORD_RESET_TIMEOUT = 3 * 24 * 3600  # liens d'activation et de réinitialisation : 3 jours

# Serveur d'autorisation OAuth 2.1 pour les assistants (assistants/oauth.py), ouvert avec le connecteur MCP (`Instance.mcp_actif`).
# Il donne accès à l'application ; il n'y connecte jamais personne par un compte extérieur.
POINT_MCP = f"{URL_PUBLIQUE}/mcp"  # seul destinataire des jetons
OAUTH2_PROVIDER = {
    "OAUTH2_VALIDATOR_CLASS": "assistants.oauth.Validateur",
    "SCOPES": {"read": "Lecture", "write": "Écriture"},
    "DEFAULT_SCOPES": ["read"],
    "OIDC_ISS_ENDPOINT": URL_PUBLIQUE,  # l'émetteur annoncé ; OpenID Connect reste éteint
    "ACCESS_TOKEN_EXPIRE_SECONDS": 3600,
    "REFRESH_TOKEN_EXPIRE_SECONDS": 30 * 24 * 3600,
    "REFRESH_TOKEN_REUSE_PROTECTION": True,
    "OAUTH2_RESPONSE_TYPES_SUPPORTED": ["code"],
    "OAUTH2_GRANT_TYPES_SUPPORTED": ["authorization_code", "refresh_token"],
    "OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED": ["none", "client_secret_basic", "client_secret_post"],
    "OAUTH2_PROTECTED_RESOURCE_IDENTIFIER": POINT_MCP,
    "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": [URL_PUBLIQUE],
    "DCR_ENABLED": True,  # pour l'annoncer ; l'enregistrement est le nôtre (assistants/oauth.py)
    # Recommandations de la RFC 9700, exigées : jetons gardés en empreinte, PKCE en S256, paramètre « iss »…
    # Manque REDIRECT_URI_SCHEME : un assistant installé sur l'ordinateur se rappelle en http (`oauth.redirection_admise`).
    **{
        f"COMPLIANT_BCP_RFC9700_{nom}": True
        for nom in (
            "IMPLICIT_GRANT", "PASSWORD_GRANT", "PKCE_METHOD", "ACCESS_TOKEN_TRANSPORT", "AUTHZ_RESPONSE_ISS", "TOKEN_STORAGE",
            "REFRESH_TOKEN", "REDIRECT_URI_MATCHING", "PKCE_REQUIRED",
        )
    },
}

LANGUAGE_CODE = "fr"
# Le français est la langue du code ; les autres viennent de locale/ (outils/traductions.sh).
LANGUAGES = [("fr", "Français"), ("it", "Italiano"), ("es", "Español"), ("en", "English"), ("de", "Deutsch"), ("nl", "Nederlands")]
FORM_RENDERER = "socle.rendu.Rendu"
TIME_ZONE = "Europe/Paris"  # avant la base ; le fuseau réglé est activé par socle.fuseau
USE_I18N = True
USE_TZ = True
LOCALE_PATHS = [BASE_DIR / "locale"]

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "statiques"
WHITENOISE_ROOT = BASE_DIR / "socle" / "racine"  # favicon et manifeste : servis à la racine, sans connexion
DATA_UPLOAD_MAX_NUMBER_FILES = 500  # dépôt en lot des partitions
# Fichiers envoyés par les utilisateurs : un volume Docker, à sauvegarder avec la base.
MEDIA_ROOT = environ.get("FICHIERS", "/fichiers")
# Destination « dossier du serveur » des sauvegardes automatiques : un second volume.
DOSSIER_SAUVEGARDES = environ.get("SAUVEGARDES", "/sauvegardes")
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

# Le serveur d'e-mails se règle dans l'application (`ReglageEmail`) ; SMTP_* n'a servi qu'à la migration socle 0050.
EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend" if DEMO else "socle.emails.EmailBackend"
EMAIL_HOST = ""  # sans serveur réglé, Django se rabattrait sur localhost
EMAIL_TIMEOUT = 10

# Les erreurs vont dans `docker compose logs`, même sans DEBUG.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"jetons": {"()": "socle.masque.MasquerJetons"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "filters": ["jetons"]}},
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "django": {"handlers": []},  # la sortie propre à Django (DEBUG) échapperait au filtre
        "django.request": {"level": "ERROR"},  # sans les simples accès refusés
    },
}

# Photos : plafond de pixels de Pillow (bombes de décompression) ; au-delà, une erreur et non un simple avertissement.
import warnings
from PIL import Image
Image.MAX_IMAGE_PIXELS = 25_000_000
warnings.simplefilter("error", Image.DecompressionBombWarning)
