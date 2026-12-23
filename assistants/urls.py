from django.urls import path
from oauth2_provider.views import OAuthProtectedResourceMetadataView, OAuthServerMetadataView

from . import views
from .mcp import point
from .oauth import si_mcp

ressource = si_mcp(OAuthProtectedResourceMetadataView.as_view())

urlpatterns = [
    path("mcp", point, name="mcp"),  # sans « / » final : l'adresse sert d'identifiant aux jetons (settings.POINT_MCP)
    path(".well-known/oauth-protected-resource/mcp", ressource, name="ressource_mcp"),
    path(".well-known/oauth-protected-resource", ressource, name="ressource"),
    path(".well-known/oauth-authorization-server", si_mcp(OAuthServerMetadataView.as_view()), name="serveur_oauth"),
    path("settings/experimental/", views.experimental, name="reglages_experimental"),
    path("profile/assistants/", views.assistants, name="assistants"),
    path("profile/assistants/apps/<int:pk>/revoke/", views.application_revoquer, name="assistants_application_revoquer"),
]
