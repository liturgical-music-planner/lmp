from django.contrib.auth.views import LogoutView
from django.urls import path, register_converter

from planning.views import accueil

from . import verifications as verif
from . import views
from . import vues_assistant as assistant
from . import vues_double_auth as dbl
from . import vues_email
from . import vues_installation as installation
from . import vues_sauvegarde as svg
from .forms import RUBRIQUES

# Rubriques des réglages dont l'adresse (en anglais) diffère de la clé interne.
SLUGS = {"identite": "branding", "repertoire": "songs", "orgues": "organs", "donnees": "data", "personnes": "people", "securite": "security", "journal": "logging"}

# Même chose pour les modèles d'e-mail.
EMAILS = {f"orgue_{fr}": f"organ-{en}" for fr, en in (("recue", "received"), ("acceptee", "accepted"), ("reduite", "shortened"), ("deplacee", "moved"), ("annulee", "cancelled"), ("refusee", "refused"))}


class CleEmail:
    regex = "[^/]+"

    def to_python(self, valeur):
        return {url: cle for cle, url in EMAILS.items()}.get(valeur, valeur)

    def to_url(self, cle):
        return EMAILS.get(cle, cle)


register_converter(CleEmail, "email")

urlpatterns = [
    path("", accueil, name="accueil"),
    path("login/", dbl.Connexion.as_view(), name="connexion"),
    path("setup/", installation.accueil, name="installation"),
    path("setup/token/", installation.jeton, name="installation_jeton"),
    path("setup/restore/", installation.restauration, name="installation_restauration"),
    path("setup/name/", installation.identite, name="installation_identite"),
    path("setup/email/", installation.email, name="installation_email"),
    path("setup/password/", installation.mot_de_passe, name="installation_mot_de_passe"),
    path("setup/organization/", installation.organisation, name="installation_organisation"),
    path("setup/language/", installation.langue, name="installation_langue"),
    path("setup/timezone/", installation.fuseau, name="installation_fuseau"),
    path("setup/done/", installation.fin, name="installation_fin"),
    path("settings/assistant/", assistant.accueil, name="assistant"),
    path("settings/assistant/<slug:nom>/", assistant.ecran, name="assistant_ecran"),
    path("login/verify/", dbl.verification, name="verification"),
    path("logout/", LogoutView.as_view(), name="deconnexion"),
    path("password/reset/", views.MotDePasseOublie.as_view(), name="password_reset"),
    path("password/set/<uidb64>/<token>/", views.ChoixMotDePasse.as_view(), name="password_reset_confirm"),
    path("password/change/", views.ChangementMotDePasse.as_view(), name="password_change"),
    path("notifications/", views.notifications, name="notifications"),
    path("notifications/latest/", views.notifications_nouvelles, name="notifications_nouvelles"),
    path("notifications/all/", views.notifications_tout, name="notifications_tout"),
    path("notifications/<int:pk>/", views.notification_ouvrir, name="notification_ouvrir"),
    path("notifications/<int:pk>/action/", views.notification_agir, name="notification_agir"),
    path("profile/name/", views.identite, name="identite"),
    path("legal/", views.page_legale, {"cle": "mentions"}, name="page_mentions"),
    path("privacy/", views.page_legale, {"cle": "donnees"}, name="page_donnees"),
    path("cookies/", views.page_legale, {"cle": "cookies"}, name="page_cookies"),
    path("consent/", views.accord, name="accord"),
    path("consent/withdraw/", views.accord_retirer, name="accord_retirer"),
    path("profile/", views.profil, name="profil"),
    path("two-factor/", dbl.double_auth, name="double_auth"),
    path("two-factor/enable/", dbl.activer, name="double_auth_activer"),
    path("two-factor/confirm/", dbl.confirmer, name="double_auth_confirmer"),
    path("two-factor/codes/", dbl.codes, name="double_auth_codes"),
    *(path(f"two-factor/remove/{u}/", dbl.desactiver, {"moyen": m}, name=f"double_auth_retirer_{m}") for u, m in (("email", "email"), ("app", "application"))),
    path("two-factor/name/", dbl.nommer, name="double_auth_nom"),
    path("two-factor/forget/", dbl.oublier, name="double_auth_oublier"),
    path("settings/users/<int:pk>/two-factor/remove/", dbl.retirer, name="double_auth_retirer"),
    path("directory/", views.annuaire, name="annuaire"),
    path("settings/users/", views.utilisateurs, name="utilisateurs"),
    path("settings/users/new/", views.utilisateur_creer, name="utilisateur_creer"),
    path("settings/users/<int:pk>/", views.utilisateur_voir, name="utilisateur_voir"),
    path("settings/users/<int:pk>/edit/", views.utilisateur_modifier, name="utilisateur_modifier"),
    path("settings/users/<int:pk>/activate/", views.utilisateur_activer, name="utilisateur_activer"),
    path("settings/users/<int:pk>/link/", views.utilisateur_lien, name="utilisateur_lien"),
    path("settings/users/<int:pk>/permissions/", views.utilisateur_droits, name="utilisateur_droits"),
    path("settings/users/<int:pk>/export/", views.export_compte, name="export_compte"),
    path("planning/guests/<int:pk>/export/", views.export_exterieur, name="export_exterieur"),
    path("settings/users/<int:pk>/erase/", views.depart_compte, name="depart_compte"),
    path("planning/guests/<int:pk>/erase/", views.depart_exterieur, name="depart_exterieur"),
    path("profile/export/", views.export_profil, name="export_profil"),
    path("settings/templates/", views.modeles, name="modeles"),
    path("settings/templates/new/", views.modele_editer, name="modele_creer"),
    path("settings/templates/<int:pk>/", views.modele_editer, name="modele_modifier"),
    path("settings/templates/<int:pk>/delete/", views.modele_supprimer, name="modele_supprimer"),
    path("settings/log/", views.journal, name="journal"),
    path("settings/", views.reglages, name="reglages"),
    *(path(f"settings/{SLUGS.get(cle, cle)}/", views.reglages, {"rubrique": cle}, name=f"reglages_{cle}") for cle in RUBRIQUES),
    path("settings/checks/", verif.page, name="reglages_verifications"),
    path("settings/checks/refresh/", verif.actualiser, name="reglages_verifications_actualiser"),
    path("settings/checks/test/", verif.tester, name="reglages_verifications_tester"),
    path("settings/mail-server/", vues_email.serveur, name="reglages_serveur_email"),
    path("settings/backups/", svg.etat, name="reglages_sauvegardes"),
    path("settings/backups/run/", svg.maintenant, name="reglages_sauvegardes_maintenant"),
    path("settings/backups/resume/", svg.reprendre, name="reglages_sauvegardes_reprendre"),
    path("settings/backups/add/", svg.ajouter, name="reglages_sauvegardes_ajouter"),
    path("settings/backups/destination/<slug:mode>/", svg.destination, name="reglages_sauvegardes_destination"),
    path("settings/backups/destination/<slug:mode>/remove/", svg.retirer, name="reglages_sauvegardes_retirer"),
    path("settings/backups/destination/<slug:mode>/connect/", svg.connexion, name="reglages_sauvegardes_connexion"),
    path("settings/backups/google/return/", svg.retour_google, name="reglages_sauvegardes_google"),
    path("settings/backups/frequency/", svg.frequence, name="reglages_sauvegardes_frequence"),
    path("settings/backups/passphrase/", svg.phrase, name="reglages_sauvegardes_phrase"),
    path("settings/data/validate/", views.donnees_valider, name="donnees_valider"),
    path("settings/emails/<email:cle>/preview/", views.email_apercu, name="email_apercu"),
    path("settings/emails/<email:cle>/test/", views.email_essai, name="email_essai"),
    path("settings/emails/reset/", views.email_retablir, name="email_retablir"),
    path("settings/emails/media/", views.mediatheque, name="mediatheque"),
    path("settings/emails/media/<int:pk>/delete/", views.mediatheque_supprimer, name="mediatheque_supprimer"),
    path("settings/emails/media/<int:pk>/", views.mediatheque_image, name="mediatheque_image"),
    path("settings/branding/logo/remove/", views.logo_retirer, name="logo_retirer"),
    path("logo/", views.logo, name="logo"),
    path("settings/branding/icon/remove/", views.icone_retirer, name="icone_retirer"),
    path("icon/", views.icone, name="icone"),
    path("settings/places/", views.lieux, name="lieux"),
    path("settings/places/new/", views.lieu_editer, name="lieu_creer"),
    path("settings/places/<int:pk>/", views.lieu_editer, name="lieu_modifier"),
    path("settings/places/<int:pk>/delete/", views.lieu_supprimer, name="lieu_supprimer"),
]
