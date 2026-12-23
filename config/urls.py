from django.urls import include, path

urlpatterns = [
    path("", include("socle.urls")),
    path("planning/", include("planning.urls")),
    path("songs/", include("repertoire.urls")),
    path("organs/", include("orgues.urls")),
    path("", include("assistants.urls")),
    path("oauth/", include("assistants.urls_oauth")),
]
