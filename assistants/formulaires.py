"""Soumettre à une page de l'application ce que la personne y aurait saisi : mêmes droits, contrôles, journal et notifications."""

import re
from html import unescape

from django.contrib.messages import ERROR, WARNING
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.backends.base import SessionBase
from django.http import HttpRequest, QueryDict
from django.utils.html import strip_tags

from .outils import ErreurOutil

ERREURS = re.compile(r'<ul class="errorlist[^"]*"(?: id="id_(\w+)_error")?>(.*?)</ul>', re.S)


def actuel(form):
    """Ce que ce formulaire enverrait si la personne n'y changeait rien."""
    return {nom: champ.prepare_value(form.get_initial_for_field(champ, nom)) for nom, champ in form.fields.items()}


def _texte(valeur):
    return "" if valeur is None or valeur is False else "1" if valeur is True else str(valeur)


def requete(compte, donnees):
    """Session et messages restent en mémoire : rien n'est renvoyé à un navigateur."""
    request = HttpRequest()
    request.method, request.path, request.user = "POST", "/", compte
    request.POST = QueryDict(mutable=True)
    for nom, valeur in donnees.items():
        request.POST.setlist(nom, [_texte(v) for v in (valeur if isinstance(valeur, list) else [valeur])])
    request.session = SessionBase()
    request._messages = FallbackStorage(request)
    return request


def avertissements(request):
    """Sans les messages « fenetre » : ils donnent à la gestion les coordonnées d'un demandeur."""
    return [str(m) for m in request._messages if m.level >= WARNING and "fenetre" not in m.extra_tags]


def soumettre(compte, vue, pk, donnees):
    """Renvoie les avertissements de la page. Une page réaffichée au lieu d'une redirection est un refus."""
    request = requete(compte, donnees)
    reponse = vue(request, *([] if pk is None else [pk]))
    textes = avertissements(request)
    if reponse.status_code != 302:
        saisies = [f"{champ} : {t}" if champ else t for champ, t in ((c, unescape(strip_tags(l)).strip()) for c, l in ERREURS.findall(reponse.content.decode()))]
        raise ErreurOutil(" ".join([*saisies, *textes]) or "L'application a refusé cette saisie.")
    if any(m.level >= ERROR for m in request._messages):
        raise ErreurOutil(" ".join(textes))
    return textes
