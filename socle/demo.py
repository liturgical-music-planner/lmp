"""Démonstration publique (DEMO=1) : on consulte, rien ne se modifie. Comptes inventés, affichés à la connexion."""

from django.conf import settings
from django.shortcuts import render
from django.urls import reverse

CHEF = "chef@exemple.org"
MUSICIEN = "claire@exemple.org"
MDP = "un-mot-de-passe-long"
JETON_EXTERIEUR = "lien-de-demonstration-d-un-exterieur-0000"


def consultation_seulement(get_response):
    def middleware(request):
        if (
            settings.DEMO
            and request.method not in ("GET", "HEAD", "OPTIONS")
            and request.path_info not in (reverse("connexion"), reverse("deconnexion"))
        ):
            return render(None, "socle/demo_refus.html", status=403)  # sans contexte, comme les autres pages d'erreur
        return get_response(request)

    return middleware
