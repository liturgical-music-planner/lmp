"""Créer, modifier, arrêter une habitude d'affectation, depuis la vue « par personne » de l'écran des rôles."""

from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.timezone import localdate, localtime
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from socle.views import droit, formulaire

from . import habitudes
from .forms import HabitudeForm, champ_suivants
from .models import Habitude, Office
from .views import suite, verrou


def proposees(request):
    """Valeurs proposées : `person`, `role`, et `service`, l'office dont on reprend le type, le jour et l'heure."""
    valeurs = {"qui": request.GET.get("person"), "fonction": request.GET.get("role"), "debut": localdate()}
    pk = request.GET.get("service", "")
    if office := Office.objects.visibles(request.user).filter(pk=pk).first() if pk.isdecimal() else None:
        debut = localtime(office.debut)
        valeurs |= {"type": office.type_id, "jour": debut.weekday(), "heure": debut.time()}
    return valeurs


@droit("planning.affecter")
def editer(request, pk=None):
    if request.method == "POST":
        verrou()
    objet = get_object_or_404(Habitude, pk=pk) if pk else None
    visibles = Office.objects.visibles(request.user)
    # À lire avant que le formulaire ne change l'habitude : on ne revient pas sur les dates déjà traitées, peut-être refusées.
    avant = set(objet.offices(visibles).values_list("pk", flat=True)) if objet else set()
    form = HabitudeForm(request.POST or None, instance=objet, initial=None if objet else proposees(request))
    if not form.is_valid():
        return formulaire(request, form, _("Modifier une habitude") if objet else _("Nouvelle habitude"), suite(request, "attribution"))
    objet = form.save()
    apres = set(objet.offices(visibles).values_list("pk", flat=True))
    if form.cleaned_data.get("retirer"):
        habitudes.retirer(request.user, objet, visibles.filter(pk__in=avant - apres))
    n, impossibles = habitudes.appliquer(request.user, visibles.filter(pk__in=apres - avant), [objet])
    faites = ngettext("%d affectation enregistrée.", "%d affectations enregistrées.", n) % n
    messages.success(request, f"{_('Habitude enregistrée.')} {faites}")
    if impossibles:
        messages.warning(request, _("Non affecté : %s.") % " ; ".join(f"{l.office.resume()} ({l.motif})" for _h, l in impossibles))
    return redirect(suite(request, "attribution"))


@droit("planning.affecter")
def arreter(request, pk):
    """Les affectations déjà faites restent, sauf demande contraire."""
    if request.method == "POST":
        verrou()
    objet = get_object_or_404(Habitude, pk=pk)
    offices = objet.offices(Office.objects.visibles(request.user))
    if request.method == "POST":
        if request.POST.get("retirer"):
            habitudes.retirer(request.user, objet, offices)
        objet.delete()
        messages.success(request, _("Habitude arrêtée."))
        return redirect(suite(request, "attribution"))
    form = forms.Form()
    if n := habitudes.postes(objet, offices).count():
        form.fields["retirer"] = champ_suivants(
            ngettext("Retirer aussi cette personne de %d office à venir", "Retirer aussi cette personne de %d offices à venir", n) % n
        )
    contexte = {"titre": _("Arrêter cette habitude ?"), "bouton": _("Arrêter"), "form": form, "retour": suite(request, "attribution")}
    contexte["detail"] = _("%s. Les offices créés ensuite ne seront plus attribués d'avance. Les affectations déjà faites restent.") % objet
    return render(request, "socle/supprimer.html", contexte)
