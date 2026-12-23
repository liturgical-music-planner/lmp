"""Pages d'aperçu et de confirmation des actions sur les offices cochés dans la vue mois."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_http_methods

from socle.views import droit

from . import masse
from .models import Fonction, Poste
from .views import page_du_jour


def retour(offices):
    return f"{page_du_jour(offices[0])}&view=month" if offices else f"{reverse('planning')}?view=month"


def choix(request):
    donnees = request.POST if request.method == "POST" else request.GET
    series = request.method == "GET" and bool(donnees.get("series"))
    return donnees, masse.selectionner(request.user, donnees.getlist("o"), series)


@require_http_methods(["GET", "POST"])
@droit("planning.affecter")
def affecter(request):
    donnees, offices = choix(request)
    fonctions = list(Fonction.objects.filter(pk__in=Poste.objects.filter(office__in=offices).values("fonction")))
    fonction = next((f for f in fonctions if str(f.pk) == donnees.get("role")), fonctions[0] if len(fonctions) == 1 else None)
    titulaire = masse.competents(fonction).get(donnees.get("person")) if fonction else None
    if request.method == "POST" and titulaire and offices:
        lignes = masse.affecter_en_masse(request.user, offices, fonction, titulaire)
        n = sum(l.possible for l in lignes)
        messages.success(request, ngettext("%d affectation enregistrée.", "%d affectations enregistrées.", n) % n)
        ignores = [f"{l.office.resume()} ({l.motif})" for l in lignes if not l.possible]
        if ignores:
            messages.warning(request, _("Non affecté : %s.") % " ; ".join(ignores))
        return redirect(retour(offices))
    if request.method == "POST":
        messages.error(request, _("Rien à faire : cochez au moins un office."))
    contexte = {"offices": offices, "fonctions": fonctions, "fonction": fonction, "titulaire": titulaire, "retour": retour(offices)}
    if fonction:
        contexte["candidats"] = masse.candidats(offices, fonction)
        contexte["choisi"] = donnees.get("person")
    if titulaire:
        lignes = masse.plan_affectation(offices, fonction, titulaire)
        masse.avertir_charge(lignes, titulaire)
        contexte["lignes"] = lignes
        contexte["possibles"] = sum(l.possible for l in lignes)
    return render(request, "planning/masse_affecter.html", contexte)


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
