"""Seuls les points utiles de django-oauth-toolkit ; l'espace de noms est celui qu'il attend pour les annoncer."""

from django.urls import path

from .oauth import Autorisation, Echange, enregistrer, si_mcp

app_name = "oauth2_provider"

urlpatterns = [
    path("authorize/", si_mcp(Autorisation.as_view()), name="authorize"),
    path("token/", si_mcp(Echange.as_view()), name="token"),
    path("register/", si_mcp(enregistrer), name="dcr-register"),
]
