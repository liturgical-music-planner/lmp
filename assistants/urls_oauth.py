"""Seuls les points utiles de django-oauth-toolkit ; l'espace de noms est celui qu'il attend pour les annoncer."""

from django.urls import path

from .oauth import Autorisation, Echange, enregistrer, si_ouvert

app_name = "oauth2_provider"

urlpatterns = [
    path("authorize/", si_ouvert(Autorisation.as_view()), name="authorize"),
    path("token/", si_ouvert(Echange.as_view()), name="token"),
    path("register/", si_ouvert(enregistrer), name="dcr-register"),
]
