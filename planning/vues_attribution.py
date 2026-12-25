"""Écran dédié à l'attribution des rôles : chaque choix est enregistré aussitôt, les personnes sont prévenues à la fin."""

from collections import Counter
from datetime import timedelta
from functools import cache

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.timezone import localdate
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from socle.emails import mail_configure
from socle.models import Instance, trier
from socle.views import droit, retenir

from . import avis, masse
from .charge import depassements, par_personne
from .forms import AttributionForm
from .models import Fonction, Office, Poste
from .mois import detail, preparer
from .views import conflits, suite, verrou


def alerter(offices, conflits):
    """Note sur chaque poste ce qui cloche (`p.charge`). Renvoie les alertes à lire et la charge de chacun sur la période.

    shortcut: quelques requêtes par office à venir ; calculer les conflits d'un bloc si une année entière devient lente."""
    actifs = [o for o in offices if not o.annule]
    a_venir = [o for o in actifs if not o.passe]
    regles = depassements(a_venir)
    alertes = []
    for o in a_venir:
        bloquants, simples = conflits(o)
        roles = {}
        for p in o.equipe:
            if p.titulaire:
                roles.setdefault(p.titulaire, []).append(p)
        for t, postes in roles.items():
            textes = bloquants.get(t, []) + simples.get(t, [])
            if len(postes) > 1:
                textes.append(_("plusieurs rôles à cet office : %s") % ", ".join(str(p.fonction) for p in postes))
            if textes:
                alertes.append((o, t, textes))
            for p in postes:
                p.charge = textes + regles[o.pk].get(t, [])
    services = Counter(t for o in actifs for t in {p.titulaire for p in o.equipe if p.titulaire})
    depasses = dict(par_personne(regles))
    return alertes, [(t, services[t], depasses.get(t, [])) for t in trier(services)]


def lignes_de(offices, fonction, titulaire, conflits):
    """Vue « par personne » : un office par ligne où ce rôle existe, coché si la personne le tient."""
    double = Instance.objects.get().double_poste
    regles = depassements(offices, tous=True)
    lignes = []
    for o in offices:
        postes = [p for p in o.equipe if p.fonction_id == fonction.pk]
        if not postes:
            continue
        bloquants, simples = conflits(o)
        l = masse.ligne(o, fonction, titulaire, bloquants, simples, double)
        l.alertes += regles.get(o.pk, {}).get(titulaire, [])
        if l.deja:  # déjà coché : ce qui cloche quand même
            l.motif, l.alertes = "", bloquants.get(titulaire, []) + l.alertes
            if sum(p.titulaire == titulaire for p in o.equipe) > 1:
                l.alertes.append(_("plusieurs rôles à cet office"))
        l.equipe = [p.titulaire for p in postes if p.titulaire and p.titulaire != titulaire]
        lignes.append(l)
    return lignes


@require_POST
@droit("planning.affecter")
def cocher(request):
    """Une case de la vue « par personne » : enregistrée aussitôt, sans prévenir."""
    verrou()
    pk, role = request.POST.get("office", ""), request.POST.get("role", "")
    if not (pk.isdecimal() and role.isdecimal()):
        raise Http404
    office = get_object_or_404(Office.objects.visibles(request.user), pk=pk, annule=False)
    fonction = get_object_or_404(Fonction, pk=role)
    cle = request.POST.get("person", "")
    postes = office.poste_set.filter(fonction=fonction).select_related("office", "personne", "exterieur")
    siens = [p for p in postes if p.titulaire and masse.cle(p.titulaire) == cle]
    if not request.POST.get("coche"):
        for poste in siens:
            avis.affecter_en_silence(request.user, poste, None)
    elif not siens:
        titulaire = masse.competents(fonction).get(cle)
        if not titulaire:
            raise Http404
        l = masse.ligne(office, fonction, titulaire, *conflits(office), Instance.objects.get().double_poste)
        if l.possible:
            avis.affecter_en_silence(request.user, l.poste, titulaire)
        else:
            messages.error(request, _("Non affecté : %s.") % f"{office.resume()} ({l.motif})")
    return redirect(suite(request, "attribution"))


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
    fonctions = detail(offices)
    cookie = f"attribution_vue_{request.user.pk}"  # le choix de chacun, même sur un poste partagé
    voulue = request.GET.get("view")
    vue = "person" if (voulue or request.COOKIES.get(cookie)) == "person" else "grid"
    calcules = cache(conflits)  # une fois par office, pour les alertes et les cases
    alertes, charge = alerter(offices, calcules)
    contexte = {
        "vue": vue,
        "alertes": alertes,
        "charge": charge,
        "form": form,
        "offices": offices,
        "fonctions": fonctions,
        "a_pourvoir": sum(o.manque for o in offices),
        "a_prevenir": trier(avis.en_attente(request.user)),
        "attente": True,  # les cases mènent au choix qui ne prévient pas
    }
    if vue == "person":
        fonction = next((f for f in fonctions if str(f.pk) == request.GET.get("role")), None)
        competents = masse.competents(fonction) if fonction else {}
        # Avec ceux qui tiennent encore ce rôle sans plus avoir la fonction : il faut pouvoir le leur retirer.
        personnes = competents | {masse.cle(p.titulaire): p.titulaire for o in offices for p in o.equipe if p.titulaire and p.fonction == fonction}
        cle = request.GET.get("person", "")
        if cle not in personnes:
            cle = ""
        contexte |= {"fonction": fonction, "personnes": personnes, "cle": cle}
        if cle:
            contexte["lignes"] = lignes_de(offices, fonction, personnes[cle], calcules)
            for l in contexte["lignes"]:
                if cle not in competents and l.possible and not l.deja:
                    l.motif = _("n'a plus cette fonction")
    reponse = render(request, "planning/attribution.html", contexte)
    if voulue:
        reponse.set_cookie(cookie, vue, max_age=365 * 86400, httponly=True, samesite="Lax", secure=settings.SESSION_COOKIE_SECURE)
    return reponse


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
