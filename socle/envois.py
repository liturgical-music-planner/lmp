"""Envoi d'un fichier avec barre de progression (voir `socle.js`)."""

from django.http import HttpResponse


def suite_des_envois(get_response):
    """Le navigateur suivrait une redirection sans la montrer, et les messages seraient perdus : il reçoit l'adresse."""

    def repondre(request):
        reponse = get_response(request)
        if "X-Envoi" in request.headers and reponse.status_code in (301, 302, 303):
            return HttpResponse(headers={"X-Suite": reponse.url})
        return reponse

    return repondre
