"""Écran dédié à l'attribution des rôles : chaque choix est enregistré aussitôt, les personnes sont prévenues à la fin."""

from collections import Counter
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.timezone import localdate, localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from socle.emails import mail_configure
from socle.models import Instance, trier
from socle.views import droit, retenir

from . import avis, habitudes, masse
from .charge import depassements, par_personne
from .filtres import FiltreOffices
from .liturgie import genres
from .models import Fonction, Habitude, Office, Poste
from .mois import detail, preparer
from .views import ANNULER, conflits, conflits_de, suite, verrou


def alerter(offices, indisponibilites):
    """Note sur chaque poste ce qui cloche (`p.charge`). Renvoie les alertes à lire et les règles dépassées par personne."""
    regles = depassements(offices)
    alertes = []
    for o in offices:
        bloquants, simples = indisponibilites[o.pk]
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
    return alertes, dict(par_personne(regles))


def charge_de(offices, personnes, regles):
    """Pour chaque personne : (personne, offices sur la période, règles dépassées)."""
    services = Counter(t for o in offices for t in {p.titulaire for p in o.equipe if p.titulaire})
    return [(t, services[t], regles.get(t, [])) for t in personnes]


def lignes_de(offices, fonction, titulaire, indisponibilites):
    """Vue « par personne » : un office par ligne où ce rôle existe, coché si la personne le tient."""
    double = Instance.objects.get().double_poste
    regles = depassements(offices, tous=True, seul=titulaire)
    lignes = []
    for o in offices:
        postes = [p for p in o.equipe if p.fonction_id == fonction.pk]
        if not postes:
            continue
        bloquants, simples = indisponibilites[o.pk]
        l = masse.ligne(o, fonction, titulaire, bloquants, simples, double)
        l.alertes += regles.get(o.pk, {}).get(titulaire, [])
        if l.deja:  # déjà coché : ce qui cloche quand même
            l.motif, l.alertes = "", bloquants.get(titulaire, []) + l.alertes
            if sum(p.titulaire == titulaire for p in o.equipe) > 1:
                l.alertes.append(_("plusieurs rôles à cet office"))
        l.equipe = [p.titulaire for p in postes if p.titulaire and p.titulaire != titulaire]
        lignes.append(l)
    return lignes


def creneaux(lignes, du, au, habitudes_gardees):
    """Vue « par personne » : les lignes groupées par jour de semaine et heure. Renvoie (créneaux courants, créneaux rares)."""
    groupes = {}
    for l in lignes:
        debut = localtime(l.office.debut)
        groupes.setdefault((debut.weekday(), debut.time()), []).append(l)
    seuil = max(2, ((au - du).days // 7 + 1) // 4)  # rare : moins d'une semaine sur quatre
    courants, rares = [], []
    for (jour, heure), du_creneau in sorted(groupes.items()):
        debut = localtime(du_creneau[0].office.debut)
        prevus = [l for l in du_creneau if l.deja]
        c = {
            "id": f"creneau-{jour}-{heure:%H%M}",
            "nom": _("Tous les %(jour)ss à %(heure)s") % {"jour": date_format(debut, "l").lower(), "heure": date_format(debut, "H:i")},
            "lignes": du_creneau,
            "prevus": prevus,
            "exceptions": len(du_creneau) - len(prevus),
            "libres": [l for l in du_creneau if not l.deja and l.possible],
            "repere": du_creneau[0].office.pk,
            "habitudes": [h for h in habitudes_gardees if (h.jour, h.heure) == (jour, heure)],
        }
        (rares if len(du_creneau) < seuil else courants).append(c)
    return (courants, rares) if courants else (rares, [])


def a_venir(acteur, fonction):
    offices = Office.objects.visibles(acteur).filter(annule=False, fin__gt=now(), pk__in=Poste.objects.filter(fonction=fonction).values("office"))
    return offices.select_related("type", "lieu").prefetch_related("poste_set").order_by("debut", "pk")


def offices_du_lot(acteur, lot, fonction, filtre, selection=()):
    """Les offices à venir d'un raccourci. `lot` : « series-<office> », « day-<office> » (même jour, même heure), « feast » ou « selection »."""
    offices = a_venir(acteur, fonction)
    genre, _sep, pk = lot.partition("-")
    if genre == "selection":
        return list(offices.filter(pk__in=[o for o in selection if o.isdecimal()]))
    if genre == "feast":
        offices = list(offices.filter(**filtre))
        return [o for o, (nature, _saison) in zip(offices, genres(offices)) if nature != "semaine"]
    repere = Office.objects.visibles(acteur).filter(pk=pk).first() if pk.isdecimal() else None
    if genre == "series" and repere and repere.serie:
        return list(offices.filter(serie=repere.serie))
    if genre == "day" and repere:
        debut = localtime(repere.debut)
        return list(offices.filter(debut__iso_week_day=debut.isoweekday(), debut__time=debut.time(), **filtre))
    return []


def lots_de(offices):
    """Raccourcis que proposent ces offices : {clé: libellé}."""
    jours, series = {}, {}
    for o in offices:
        debut = localtime(o.debut)
        quand = {"jour": date_format(debut, "l").lower(), "heure": date_format(debut, "H:i"), "office": str(o)}
        jours.setdefault((debut.weekday(), debut.time()), (f"day-{o.pk}", _("Tous les %(jour)ss à %(heure)s") % quand))
        if o.serie:
            series.setdefault(o.serie, (f"series-{o.pk}", _("Toute la série : %(office)s du %(jour)s à %(heure)s") % quand))
    return dict([*jours.values(), *series.values()])


def raccourcis(acteur, lots, fonction, titulaire, filtre, selection=()):
    """Ce que ferait chaque raccourci, annoncé avant d'agir. Ceux qui n'ont plus rien à dire sont omis."""
    resultat = []
    for lot, nom in lots.items():
        lignes = masse.plan_affectation(offices_du_lot(acteur, lot, fonction, filtre, selection), fonction, titulaire)
        possibles, impossibles = sum(l.possible for l in lignes), [l for l in lignes if not l.possible and not l.deja]
        if possibles or impossibles:
            repere = lot.removeprefix("day-") if lot.startswith("day-") else ""  # peut devenir une habitude
            resultat.append({"lot": lot, "nom": nom, "possibles": possibles, "impossibles": impossibles, "repere": repere})
    return resultat


def habitudes_de(acteur, titulaire):
    """Habitudes de cette personne avec leurs dates restées sans elle (`manques`) ; sans personne choisie : toutes, sans ce détail."""
    liste = Habitude.objects.select_related("fonction", "type", "personne", "exterieur")
    if not titulaire:
        noms = trier({h.titulaire for h in liste})
        return sorted(liste, key=lambda h: noms.index(h.titulaire))
    liste = [h for h in liste if h.titulaire == titulaire]
    for h in liste:
        h.manques = [l for l in habitudes.plan(h, Office.objects.visibles(acteur)) if not l.deja]
    return liste


@require_POST
@droit("planning.affecter")
def affecter_lot(request):
    """Un raccourci : affecte partout où c'est possible (`retirer` : retire partout), sans prévenir."""
    verrou()
    role, form = request.POST.get("role", ""), FiltreOffices(request.POST)
    if not (role.isdecimal() and form.is_valid()):
        raise Http404
    fonction = get_object_or_404(Fonction, pk=role)
    offices = offices_du_lot(request.user, request.POST.get("lot", ""), fonction, form.type_ou_groupe(), request.POST.getlist("o"))
    cle = request.POST.get("person", "")
    if request.POST.get("retirer"):  # même sans plus avoir la fonction, comme dans `cocher`
        postes = Poste.objects.filter(office__in=offices, fonction=fonction).select_related("office", "personne", "exterieur")
        siens = [p for p in postes if p.titulaire and masse.cle(p.titulaire) == cle]
        for poste in siens:
            avis.affecter_en_silence(request.user, poste, None)
        messages.success(request, ngettext("%d affectation retirée.", "%d affectations retirées.", len(siens)) % len(siens))
        return redirect(suite(request, "attribution"))
    titulaire = masse.competents(fonction).get(cle)
    if not titulaire:
        raise Http404
    n, ignores = 0, []
    for office in offices:  # un par un : les conflits tiennent compte de ce qui vient d'être enregistré
        [l] = masse.plan_affectation([office], fonction, titulaire)
        if l.possible:
            avis.affecter_en_silence(request.user, l.poste, titulaire)
            n += 1
        elif not l.deja:
            ignores.append(f"{office.resume()} ({l.motif})")
    messages.success(request, ngettext("%d affectation enregistrée.", "%d affectations enregistrées.", n) % n)
    if ignores:
        messages.warning(request, _("Non affecté : %s.") % " ; ".join(ignores))
    return redirect(suite(request, "attribution"))


def depuis_selection(request):
    """Offices cochés sur le planning : « Par personne » sur leur période, au rôle qu'ils demandent."""
    choisis = masse.selectionner(request.user, request.GET.getlist("o"), bool(request.GET.get("series")))
    choisis = [o for o in choisis if not o.annule and not o.est_passe]
    if not choisis:
        messages.error(request, _("Aucun office à venir dans la sélection."))
        return redirect("attribution")
    fonction = Fonction.objects.filter(pk__in=Poste.objects.filter(office__in=choisis).values("fonction")).first()
    du = max(localdate(choisis[0].debut), localdate())
    au = min(max(localdate(choisis[-1].debut), du), du + timedelta(days=365))
    parametres = [("view", "person"), ("role", fonction.pk if fonction else ""), ("from", du), ("to", au)]
    return redirect(f"{reverse('attribution')}?{urlencode(parametres + [('o', o.pk) for o in choisis])}")


@require_POST
@droit("planning.affecter")
def cocher(request):
    """Un office du calendrier « par personne » : enregistrée aussitôt, sans prévenir."""
    verrou()
    pk, role = request.POST.get("office", ""), request.POST.get("role", "")
    if not (pk.isdecimal() and role.isdecimal()):
        raise Http404
    office = get_object_or_404(Office.objects.visibles(request.user), pk=pk, annule=False, fin__gt=now())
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
    if "o" in request.GET and "view" not in request.GET:
        return depuis_selection(request)
    retenir(request)
    form = FiltreOffices(request.GET)
    offices = []
    if form.is_valid():
        periode = (form.cleaned_data["du"], form.cleaned_data["au"])
        offices = Office.objects.visibles(request.user).filter(annule=False, fin__gt=now(), debut__date__range=periode)
        equipes = Prefetch("poste_set", Poste.objects.select_related("fonction", "personne", "exterieur"))
        offices = list(offices.select_related("type", "lieu").prefetch_related(equipes))
    preparer(offices)
    fonctions = detail(offices)  # de toute la période : le choix du rôle ne dépend pas des filtres
    affiches = offices
    if offices:
        if filtre := form.type_ou_groupe():
            retenus = set(Office.objects.filter(pk__in=[o.pk for o in offices], **filtre).values_list("pk", flat=True))
            affiches = [o for o in affiches if o.pk in retenus]
        affiches = form.selon_les_jours(affiches)
    cookie = f"attribution_vue_{request.user.pk}"  # le choix de chacun, même sur un poste partagé
    voulue = request.GET.get("view")
    vue = "person" if (voulue or request.COOKIES.get(cookie)) == "person" else "grid"
    indisponibilites = conflits_de(offices)  # une seule fois, pour les alertes et les cases
    alertes, regles = alerter(offices, indisponibilites)
    contexte = {
        "vue": vue,
        "alertes": alertes,
        "form": form,
        "periode_vide": not offices,
        "a_prevenir": trier(avis.en_attente(request.user)),
        "attente": True,  # les cases mènent au choix qui ne prévient pas
        "annuler": request.session.pop(ANNULER, None),
    }
    fonction = next((f for f in fonctions if str(f.pk) == request.GET.get("role")), None)
    fonction = fonction or next(iter(fonctions), None)
    competents = masse.competents(fonction) if fonction else {}
    # Avec ceux qui tiennent encore ce rôle sans plus avoir la fonction : il faut pouvoir le leur retirer.
    personnes = competents | {masse.cle(p.titulaire): p.titulaire for o in offices for p in o.equipe if p.titulaire and p.fonction == fonction}
    charges = list(personnes.values())
    filtre = form.type_ou_groupe() if form.is_valid() else {}
    if vue == "person":
        cle = request.GET.get("person", "")
        if cle not in personnes:
            cle = ""
        lignes, selection = [], request.GET.getlist("o")
        if cle:
            # Complets compris : « tenu par » se voit, et ce que la personne tient se retire.
            lignes = lignes_de(affiches, fonction, personnes[cle], indisponibilites)
            for l in lignes:
                if cle not in competents and l.possible and not l.deja:
                    l.motif = _("n'a plus cette fonction")
            if cle in competents:
                # « day- » : remplacés par les lignes de créneau
                lots = {k: v for k, v in lots_de([l.office for l in lignes]).items() if not k.startswith("day-")}
                if lignes:
                    lots["feast"] = _("Dimanches et fêtes (tous ceux à venir)")
                if selection:
                    lots = {"selection": _("Les offices sélectionnés")} | lots
                contexte["raccourcis"] = raccourcis(request.user, lots, fonction, personnes[cle], filtre, selection)
        contexte |= {"cle": cle, "titulaire": personnes.get(cle), "competent": cle in competents, "lignes": lignes, "selection": selection}
        contexte["habitudes"] = habitudes_de(request.user, personnes.get(cle))
        if form.is_valid():
            du = form.cleaned_data["du"]
            gardees = [h for h in contexte["habitudes"] if cle and h.fonction == fonction]
            contexte["creneaux"], contexte["rares"] = creneaux(lignes, du, form.cleaned_data["au"], gardees)
            contexte["offices_rares"] = sum(len(c["lignes"]) for c in contexte["rares"])
            premier = du.replace(day=1)
            contexte |= {
                "services": form.cleaned_data["offices"],
                "mois_precedent": (premier - timedelta(days=1)).strftime("%Y-%m") if premier > localdate() else "",
                "mois_suivant": (premier + timedelta(days=31)).strftime("%Y-%m"),
            }
    else:
        if form.masquer:
            affiches = [o for o in affiches if o.manque]
        if contexte["annuler"]:  # après un choix : la série, ou le même jour à la même heure
            poste = Poste.objects.filter(pk=contexte["annuler"][0]).select_related("office__type", "personne", "exterieur").first()
            if poste and poste.titulaire and masse.cle(poste.titulaire) in masse.competents(poste.fonction):
                contexte |= {
                    "raccourcis": raccourcis(request.user, lots_de([poste.office]), poste.fonction, poste.titulaire, filtre),
                    "cle": masse.cle(poste.titulaire),
                    "titulaire": poste.titulaire,
                    "role_lot": poste.fonction_id,
                    "services": form.cleaned_data["offices"] if form.is_valid() else "",
                }
    charge = charge_de(offices, charges, regles) if offices else []
    if vue == "person":  # la liste des personnes : nom et barre
        totaux = {masse.cle(t): n for t, n, _r in charge}
        contexte["personnes"] = [(c, t, totaux.get(c, 0)) for c, t in personnes.items()]
    contexte |= {
        "fonction": fonction,
        "role_lot": contexte.get("role_lot") or (fonction.pk if fonction else ""),
        "offices": affiches,
        "fonctions_periode": fonctions,
        "fonctions": detail(affiches),
        "a_pourvoir": sum(o.manque for o in affiches),
        "charge": charge,
        "charge_max": max((n for _t, n, _r in charge), default=0),
    }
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
