"""Réglages › Serveur d'e-mails, réservé aux administrateurs : saisie, essai de connexion, e-mail d'essai."""

import logging
import smtplib
import socket
import ssl

from django.contrib import messages
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.mail.backends import smtp
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters

from .droits import journaliser
from .forms import ServeurEmailForm
from .models import ReglageEmail
from .views import ESSAIS_EMAIL_DUREE, ESSAIS_EMAIL_MAX, onglets_reglages
from .vues_double_auth import MotDePasseForm

DELAI = 10  # secondes : la page attend la réponse du serveur

# Le plus précis d'abord ; aucun ne cite la saisie.
ERREURS = (
    (smtplib.SMTPAuthenticationError, gettext_lazy("identifiant ou mot de passe refusé par le serveur")),
    (smtplib.SMTPSenderRefused, gettext_lazy("adresse d'expéditeur refusée par le serveur")),
    (smtplib.SMTPRecipientsRefused, gettext_lazy("votre adresse a été refusée par le serveur")),
    (smtplib.SMTPNotSupportedError, gettext_lazy("le serveur ne propose pas ce qui est demandé (chiffrement ou authentification) : vérifiez le port")),
    (socket.gaierror, gettext_lazy("serveur introuvable : vérifiez son nom")),
    (ConnectionRefusedError, gettext_lazy("connexion refusée : vérifiez le serveur et le port")),
    (TimeoutError, gettext_lazy("le serveur ne répond pas : vérifiez le serveur et le port")),
    (ssl.SSLError, gettext_lazy("échec du chiffrement : essayez le port 587, ou 465")),
    (smtplib.SMTPServerDisconnected, gettext_lazy("le serveur a coupé la connexion : vérifiez le port")),
    (ValueError, gettext_lazy("nom du serveur ou adresse invalide")),  # UnicodeError compris
)


def expliquer(erreur, secret=""):
    for genre, texte in ERREURS:
        if isinstance(erreur, genre):
            return str(texte)
    detail = str(erreur).replace(secret, "***") if secret else str(erreur)  # un serveur peut répéter ce qu'il reçoit
    logging.getLogger(__name__).warning("Serveur d'e-mails, erreur non reconnue (%s) : %r", type(erreur).__name__, detail[:300])
    return _("erreur inattendue ; le détail est dans les journaux du serveur")


def essayer(request, reglage, envoi):
    """Connexion et authentification avec la saisie en cours ; `envoi` : un e-mail d'essai à l'administrateur."""
    cle = f"essai_envois:{request.user.pk}"  # le même compteur que la vue d'ensemble
    cache.add(cle, 0, ESSAIS_EMAIL_DUREE)
    if cache.incr(cle) > ESSAIS_EMAIL_MAX:
        return messages.error(request, _("Trop d'essais envoyés. Réessayez dans quelques minutes."))
    if not reglage.hote:
        return messages.error(request, _("Indiquez d'abord le serveur."))
    parametres = reglage.parametres() | {"timeout": DELAI}
    journaliser(request.user, gettext_lazy("E-mail d'essai demandé") if envoi else gettext_lazy("Connexion au serveur d'e-mails testée"), reglage)
    try:
        if envoi:
            mail.EmailMessage(
                _("E-mail d'essai"), _("Cet e-mail confirme que l'envoi fonctionne."), reglage.adresse_expediteur, [request.user.email],
                connection=mail.get_connection(**parametres),
            ).send()
        else:
            connexion = smtp.EmailBackend(**parametres)
            connexion.open()
            connexion.close()
    except (OSError, ValueError) as e:  # OSError comprend les erreurs SMTP
        messages.error(request, _("Échec : %s.") % expliquer(e, parametres["password"]))
    else:
        messages.success(request, _("Essai envoyé à votre adresse.") if envoi else _("Connexion réussie."))


@sensitive_post_parameters()
@never_cache
def serveur(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    form = ServeurEmailForm(request.POST or None, reglage=ReglageEmail.charger())
    # À part : le formulaire du serveur sert aussi sans compte ; le préfixe distingue les deux mots de passe.
    confirmation = MotDePasseForm(request.POST or None, compte=request.user, prefix="compte")
    action = request.POST.get("action")
    if confirmation.is_valid() and form.is_valid():  # aucun essai réseau sans le mot de passe du compte
        if action in ("tester", "envoyer"):
            essayer(request, form.reglage, action == "envoyer")
        else:
            form.enregistrer()
            messages.success(request, _("Réglages enregistrés.") if form.reglage.hote else _("Serveur retiré : aucun e-mail ne part."))
            return redirect("reglages_serveur_email")
    onglets = onglets_reglages(request.user, "serveur_email")
    return render(request, "socle/serveur_email.html", {"form": form, "confirmation": confirmation, "onglets": onglets})
