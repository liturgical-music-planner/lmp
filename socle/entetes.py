"""Content-Security-Policy : ce que les pages ont le droit de charger."""

import secrets

from django.conf import settings
from django.template.loader import render_to_string
from django.utils.translation import override

from .langues import du_navigateur

# Scripts : seuls ceux du site et ceux portant le nonce de la requête (pas de gestionnaire onclick en ligne).
# 'unsafe-inline' reste pour les styles. 'wasm-unsafe-eval' et worker-src : pdf.js.
POLITIQUE = "; ".join((
    "default-src 'self'",
    "script-src 'self' 'nonce-{nonce}' 'wasm-unsafe-eval'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    "worker-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
))


def politique_de_contenu(get_response):
    def middleware(request):
        request.csp_nonce = secrets.token_urlsafe(16)
        reponse = get_response(request)
        if "Content-Security-Policy" not in reponse:  # les vues qui isolent un contenu gardent la leur
            suffixe = "" if settings.CSP_BLOQUANTE else "-Report-Only"
            reponse[f"Content-Security-Policy{suffixe}"] = POLITIQUE.format(nonce=request.csp_nonce)
        return reponse

    return middleware


def hote_attendu(get_response):
    """Refuse les autres domaines dès l'entrée : WhiteNoise servirait ses fichiers sans regarder l'en-tête Host."""
    def middleware(request):
        request.get_host()  # lève DisallowedHost : réponse 400
        return get_response(request)

    return middleware


def pages_d_erreur(get_response):
    """Une réponse d'erreur vide (405, 400) laisserait le navigateur afficher sa propre page."""
    def middleware(request):
        reponse = get_response(request)
        if reponse.status_code >= 400 and not reponse.streaming and not reponse.content and request.accepts("text/html"):
            with override(du_navigateur(request) or settings.LANGUAGE_CODE):
                reponse.content = render_to_string("socle/erreur.html")
            reponse["Content-Type"] = "text/html; charset=utf-8"
            reponse["Content-Length"] = len(reponse.content)
        return reponse

    return middleware
