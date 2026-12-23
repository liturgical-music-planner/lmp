from django.urls import path
from oauth2_provider.views import OAuthProtectedResourceMetadataView, OAuthServerMetadataView

from . import views
from .mcp import point
from .oauth import si_mcp, si_ouvert

ressource = si_mcp(si_ouvert(OAuthProtectedResourceMetadataView.as_view()))

urlpatterns = [
    path("mcp", point, name="mcp"),  # sans « / » final : l'adresse sert d'identifiant aux jetons (settings.POINT_MCP)
    path(".well-known/oauth-protected-resource/mcp", ressource, name="ressource_mcp"),
    path(".well-known/oauth-protected-resource", ressource, name="ressource"),
    path(".well-known/oauth-authorization-server", si_ouvert(OAuthServerMetadataView.as_view()), name="serveur_oauth"),
    path("settings/experimental/", views.experimental, name="reglages_experimental"),
    path("profile/assistants/", views.assistants, name="assistants"),
    path("profile/assistants/tokens/new/", views.jeton_creer, name="assistants_jeton_creer"),
    path("profile/assistants/tokens/<int:pk>/revoke/", views.jeton_revoquer, name="assistants_jeton_revoquer"),
    path("profile/assistants/apps/<int:pk>/revoke/", views.application_revoquer, name="assistants_application_revoquer"),
]
