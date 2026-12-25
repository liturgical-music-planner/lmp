"""Page de confirmation de la suppression sur les offices cochés dans la vue mois."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_http_methods

from socle.views import droit

from . import masse
from .views import page_du_jour


def retour(offices):
    return f"{page_du_jour(offices[0])}&view=month" if offices else f"{reverse('planning')}?view=month"


def choix(request):
    donnees = request.POST if request.method == "POST" else request.GET
    series = request.method == "GET" and bool(donnees.get("series"))
    return donnees, masse.selectionner(request.user, donnees.getlist("o"), series)


@require_http_methods(["GET", "POST"])
@droit("planning.supprimer_office")
def supprimer(request):
    _donnees, offices = choix(request)
    possibles = masse.supprimables(offices)
    if request.method == "POST":
        if not request.POST.get("confirmer"):
            messages.error(request, _("Cochez la case pour confirmer."))
        else:
            n = masse.supprimer_en_masse(request.user, possibles)
            messages.success(request, ngettext("%d office supprimé.", "%d offices supprimés.", n) % n)
            return redirect(retour(offices))
    contexte = {"offices": offices, "possibles": len(possibles), "retour": retour(offices)}
    return render(request, "planning/masse_supprimer.html", contexte)
