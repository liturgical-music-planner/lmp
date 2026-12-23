"""Serveur d'autorisation OAuth 2.1 pour les assistants, porté par django-oauth-toolkit et resserré ici.

Il laisse un administrateur de l'application autoriser un assistant. L'inverse n'existe pas : aucun compte extérieur n'ouvre de session ici.
Un seul destinataire possible (le point MCP), le seul échange par code avec PKCE, et aucune requête vers l'extérieur.
"""

import json
import re
from functools import wraps
from urllib.parse import parse_qs, urlsplit

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from oauth2_provider.forms import AllowForm
from oauth2_provider.generators import generate_client_secret
from oauth2_provider.models import Application
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.views import AuthorizationView, TokenView

from socle import debit
from socle.droits import journaliser
from socle.entetes import POLITIQUE
from socle.models import Instance

from .acces import ECRITURE, LECTURE

CLIENTS_MAX = 10  # enregistrements par heure et par adresse
JETONS_MAX = 60  # échanges par minute et par adresse
CORPS_MAX = 16 * 1024
ADRESSES_MAX = 10
BOUCLE = ("127.0.0.1", "localhost")  # l'ordinateur de la personne ; [::1] ne s'écrit pas dans une politique de contenu
METHODES = ("none", "client_secret_basic", "client_secret_post")
ECHANGES = ("authorization_code", "refresh_token")


def si_mcp(vue):
    """404 tant que l'administrateur n'a pas activé le connecteur."""

    @wraps(vue)
    def enveloppe(request, *args, **kwargs):
        if not Instance.objects.get().mcp_actif:
            raise Http404
        return vue(request, *args, **kwargs)

    return enveloppe


class Validateur(OAuth2Validator):
    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        """L'adresse enregistrée, au caractère près : la bibliothèque tolère un autre port sur 127.0.0.1."""
        return redirect_uri in request.client.redirect_uris.split()

    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        return super().validate_refresh_token(refresh_token, client, request, *args, **kwargs) and request.user.is_active and request.user.is_superuser


# Enregistrement d'un assistant (RFC 7591)


def redirection_admise(adresse):
    """https, ou http vers l'ordinateur de la personne. L'hôte finit dans un en-tête : rien d'autre que des lettres, chiffres, points et tirets."""
    if not isinstance(adresse, str) or len(adresse) > 500 or not re.fullmatch(r"[!-~]+", adresse) or re.search(r"[\\#*\"'<>]", adresse):
        return False
    try:
        url = urlsplit(adresse)
        url.port  # lève ValueError s'il est impossible
    except ValueError:
        return False
    if not re.fullmatch(r"[A-Za-z0-9.-]+(:[0-9]+)?", url.netloc):
        return False
    return url.scheme == "https" or url.scheme == "http" and url.hostname in BOUCLE


def _refus(code, description, statut=400):
    return JsonResponse({"error": code, "error_description": description}, status=statut, headers={"Cache-Control": "no-store"})


@csrf_exempt  # aucun cookie n'est lu : l'assistant s'annonce, sans rien obtenir avant l'accord d'un compte
@login_not_required
@require_POST
def enregistrer(request):
    if debit.compter(request, "oauth_client", 60 * 60) > CLIENTS_MAX:
        return _refus("temporarily_unavailable", "Too many registrations, retry later", 429)
    if len(request.body) > CORPS_MAX:
        return _refus("invalid_client_metadata", "Request too large")
    try:
        demande = json.loads(request.body)
    except (ValueError, RecursionError):
        demande = None
    if not isinstance(demande, dict):
        return _refus("invalid_client_metadata", "Request body must be a JSON object")
    adresses = demande.get("redirect_uris")
    if not isinstance(adresses, list) or not 0 < len(adresses) <= ADRESSES_MAX or not all(map(redirection_admise, adresses)):
        return _refus("invalid_redirect_uri", "redirect_uris must be https, or http on 127.0.0.1 or localhost")
    methode, echanges = demande.get("token_endpoint_auth_method", "client_secret_basic"), demande.get("grant_types", ["authorization_code"])
    if methode not in METHODES:
        return _refus("invalid_client_metadata", "Unsupported token_endpoint_auth_method")
    if not isinstance(echanges, list) or "authorization_code" not in echanges:
        return _refus("invalid_client_metadata", "grant_types must include authorization_code")
    nom = demande.get("client_name")
    nom = " ".join("".join(c if c.isprintable() else " " for c in nom).split())[:80] if isinstance(nom, str) else ""
    secret = generate_client_secret()
    application = Application(
        name=nom or urlsplit(adresses[0]).hostname, redirect_uris=" ".join(adresses), client_secret=secret,
        client_type=Application.CLIENT_PUBLIC if methode == "none" else Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE, registration_source=Application.RegistrationSource.DCR,
    )
    try:
        application.full_clean()
    except ValidationError:
        return _refus("invalid_client_metadata", "Invalid metadata")
    application.save()
    reponse = {
        "client_id": application.client_id, "client_id_issued_at": int(application.created.timestamp()), "client_name": application.name,
        "redirect_uris": adresses, "grant_types": list(ECHANGES), "response_types": ["code"], "token_endpoint_auth_method": methode,
    }
    if methode != "none":
        reponse |= {"client_secret": secret, "client_secret_expires_at": 0}
    return JsonResponse(reponse, status=201, headers={"Cache-Control": "no-store"})


# Accord de la personne, une fois connectée (les intergiciels ont déjà exigé le second facteur)


class AccordForm(AllowForm):
    ecriture = forms.BooleanField(
        label=gettext_lazy("Autoriser aussi l'écriture"), required=False,
        help_text=gettext_lazy("L'assistant pourra créer, modifier et supprimer avec vos droits, si l'administrateur a autorisé l'écriture."),
    )


@method_decorator(never_cache, name="dispatch")
class Autorisation(AuthorizationView):
    template_name = "assistants/autorisation.html"
    form_class = AccordForm

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied(gettext_lazy("Seul un administrateur peut autoriser un assistant."))
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        demande = request.GET.copy()
        if demande.getlist("resource") not in ([], [settings.POINT_MCP]):
            return self.render_to_response({"error": {"error": "invalid_target"}}, status=400)
        demande["approval_prompt"] = "force"  # toujours demander : l'assistant ne choisit pas de s'en passer
        request.GET = demande
        return super().get(request, *args, **kwargs)

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if ECRITURE not in (form["scope"].value() or "").split():
            del form.fields["ecriture"]
        return form

    def render_to_response(self, context, **kwargs):
        if not context.get("redirect_uri"):  # une erreur, sans formulaire
            return super().render_to_response(context, **kwargs)
        url = urlsplit(context["redirect_uri"])
        reponse = super().render_to_response(context | {"destination": url.hostname, "locale": url.hostname in BOUCLE}, **kwargs)
        # Le navigateur applique « form-action » à la redirection qui suit l'accord.
        politique = POLITIQUE.format(nonce=self.request.csp_nonce)
        reponse["Content-Security-Policy"] = politique.replace("form-action 'self'", f"form-action 'self' {url.scheme}://{url.netloc}")
        return reponse

    def form_invalid(self, form):  # champs cachés retouchés : rien à corriger à l'écran
        return self.render_to_response({"error": {"error": "invalid_request"}}, status=400)

    def form_valid(self, form):
        application = get_object_or_404(Application, client_id=form.cleaned_data["client_id"])
        portees = [LECTURE, ECRITURE] if form.cleaned_data.get("ecriture") else [LECTURE]
        form.cleaned_data |= {"scope": " ".join(portees), "resource": settings.POINT_MCP}
        reponse = super().form_valid(form)
        if "code" in parse_qs(urlsplit(reponse.headers.get("Location", "")).query):
            detail = gettext_lazy("lecture et écriture") if ECRITURE in portees else gettext_lazy("lecture")
            journaliser(self.request.user, gettext_lazy("Assistant autorisé"), application.name, detail, module="assistants")
        return reponse


@method_decorator([csrf_exempt, login_not_required], name="dispatch")  # l'assistant présente son code et sa preuve PKCE, sans cookie
class Echange(TokenView):
    def post(self, request, *args, **kwargs):
        if debit.compter(request, "oauth_jeton", 60) > JETONS_MAX:
            return _refus("temporarily_unavailable", "Too many requests, retry later", 429)
        if request.POST.get("grant_type") not in ECHANGES:
            return _refus("unsupported_grant_type", "Only authorization_code and refresh_token")
        return super().post(request, *args, **kwargs)
