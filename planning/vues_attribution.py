"""Écran dédié à l'attribution des rôles : chaque choix est enregistré aussitôt, les personnes sont prévenues à la fin."""

from datetime import timedelta

from django.contrib import messages
from django.db import transaction
from django.db.models import Prefetch
from django.shortcuts import redirect, render
from django.utils.timezone import localdate
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from socle.emails import mail_configure
from socle.models import trier
from socle.views import droit, retenir

from . import avis
from .forms import AttributionForm
from .models import Office, Poste
from .mois import detail, preparer
from .views import suite, verrou


@never_cache  # « Précédent » ne doit pas montrer une équipe périmée
@droit("planning.affecter")
def attribution(request):
    retenir(request)
    aujourdhui = localdate()
    defaut = {"from": aujourdhui.isoformat(), "to": (aujourdhui + timedelta(days=27)).isoformat()}
    form = AttributionForm(request.GET if "from" in request.GET else defaut)
    offices = []
    if form.is_valid():
        periode = (form.cleaned_data["du"], form.cleaned_data["au"])
        offices = Office.objects.visibles(request.user).filter(annule=False, debut__date__range=periode)
        equipes = Prefetch("poste_set", Poste.objects.select_related("fonction", "personne", "exterieur"))
        offices = list(offices.select_related("type", "lieu").prefetch_related(equipes))
    preparer(offices)
    contexte = {
        "form": form,
        "offices": offices,
        "fonctions": detail(offices),
        "a_pourvoir": sum(o.manque for o in offices),
        "a_prevenir": trier(avis.en_attente(request.user)),
        "attente": True,  # les cases mènent au choix qui ne prévient pas
    }
    return render(request, "planning/attribution.html", contexte)


@require_POST
@droit("planning.affecter")
def prevenir(request):
    verrou()  # deux clics ne préviennent qu'une fois
    partis = avis.prevenir(request.user)
    n = len(partis)
    messages.success(request, ngettext("%d personne prévenue.", "%d personnes prévenues.", n) % n)
    if partis and not mail_configure():
        messages.warning(request, _("Dans l'application seulement : l'envoi d'e-mails n'est pas réglé."))
    elif partis:

        def envoyer():
            if echecs := avis.envoyer_par_mail(partis):
                messages.warning(request, _("E-mail non envoyé, avis visible dans l'application : %s.") % ", ".join(map(str, echecs)))

        transaction.on_commit(envoyer)  # le verrou est rendu avant de parler au serveur d'e-mails
    return redirect(suite(request, "attribution"))
