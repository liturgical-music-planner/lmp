"""« Préparer les programmes » (réunions) : choix des offices, puis un office à la fois ; chaque choix est enregistré aussitôt."""

from datetime import timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.timezone import localdate
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache

from planning.masse import selectionner
from planning.models import Office, Poste, TypeOffice, prepare_programmes

from .forms import MakerForm
from .models import Moment, Temps
from .programme import contexte_lectures, depart, enregistrer, jour_liturgique, lues, messes_entieres, poser_messe, saison_du_jour, voisins
from .views import composeur, preparer


def offices_maker(personne, demande):
    """Offices à préparer, dans l'ordre : ceux cochés dans le planning (`o`), sinon ceux d'une période et de types donnés.

    Uniquement ceux que la personne peut composer (mêmes droits que `Acces.compose`)."""
    if "o" in demande:
        offices = Office.objects.filter(pk__in=[o.pk for o in selectionner(personne, demande.getlist("o"), bool(demande.get("series")))])
    else:
        form = MakerForm(demande)
        if not form.is_valid():
            return []
        d = form.cleaned_data
        offices = Office.objects.visibles(personne).filter(debut__date__range=(d["du"], d["au"]), type__in=d["type"])
    if not personne.has_perm("repertoire.composer_programmes"):
        offices = offices.filter(pk__in=Poste.objects.filter(personne=personne, fonction__compose=True).values("office"))
    return list(offices.filter(annule=False).select_related("type", "lieu").order_by("debut", "pk"))


@never_cache
def maker(request):
    """Choix des offices ; une fois faits, ouvre le premier. La liste voyage dans l'adresse."""
    if not prepare_programmes(request.user):
        raise PermissionDenied
    choisi = "o" in request.GET or "from" in request.GET
    if choisi and (offices := offices_maker(request.user, request.GET)):
        return redirect(f"{reverse('maker_office', args=[offices[0].pk])}?{request.GET.urlencode()}")
    aujourdhui = localdate()
    defaut = {"du": aujourdhui, "au": aujourdhui + timedelta(days=27), "type": list(TypeOffice.objects.all())}
    form = MakerForm(request.GET if "from" in request.GET else None, initial=defaut)
    return render(request, "repertoire/maker.html", {"form": form, "aucun": choisi and (not form.is_bound or form.is_valid())})


@never_cache
@composeur
def maker_office(request, acces):
    version, erreur = str(acces.programme.version if acces.programme else 0), ""
    if request.method == "POST":
        if "meeting" in request.POST:  # notes de réunion : hors du programme, donc ni version ni avis
            Office.objects.filter(pk=acces.office.pk).update(note_reunion=request.POST["meeting"].strip()[:5000])
            return HttpResponse(_("Enregistré."))
        try:
            lignes = lues(request.POST)
        except ValueError:
            return HttpResponseBadRequest()
        if "mass" in request.POST:  # rend les lignes ; la page les enregistre comme tout autre choix
            poses, laisses, absents = poser_messe(lignes, request.POST["mass"], "replace" in request.POST)
            contexte = {"acces": acces, "lignes": preparer(lignes), "moments": Moment.par_etiquette(), "maker": True}
            return render(request, "repertoire/_maker_messe.html", contexte | {"poses": poses, "laisses": laisses, "absents": absents})
        recue = request.POST.get("version")
        # Jamais de publication ici : un brouillon ne prévient personne.
        fait = enregistrer(acces, request.user, lignes, recue, False)
        if "HX-Request" in request.headers:  # enregistrement d'un brouillon à chaque choix
            contexte = {"version": int(recue) + 1 if fait else recue, "conflit": not fait, "fait": fait, "oob": True}
            return render(request, "repertoire/_maker_etat.html", contexte)
        if fait:  # programme publié : envoi explicite, qui prévient comme l'écran de composition
            messages.success(request, _("Programme enregistré."))
            return redirect(request.get_full_path())
        erreur = _("Quelqu'un a modifié ce programme entre-temps. Enregistrer de nouveau remplacera ses changements.")
    else:
        lignes = depart(acces)
    offices = offices_maker(request.user, request.GET)
    ids = [o.pk for o in offices]
    rang = ids.index(acces.office.pk) if acces.office.pk in ids else None
    contexte = contexte_lectures(acces) | {
        "acces": acces,
        "office": acces.office,
        "jour": jour_liturgique(acces.office),
        "temps": Temps.Saison(saison_du_jour(acces.office)).label,
        "voisins": voisins(acces),
        "messes": messes_entieres(),
        "programme": acces.programme,
        "brouillon": not (acces.programme and acces.programme.publie),
        "version": version,
        "lignes": preparer(lignes),
        "moments": Moment.par_etiquette(),
        "erreur": erreur,
        "maker": True,
        "demande": request.GET.urlencode(),
        "rang": None if rang is None else rang + 1,
        "total": len(ids),
        "precedent": offices[rang - 1] if rang else None,
        "suivant": offices[rang + 1] if rang is not None and rang + 1 < len(ids) else None,
    }
    return render(request, "repertoire/maker_office.html", contexte)
