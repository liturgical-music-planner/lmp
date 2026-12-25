"""« Préparer les programmes » (réunions) : choix des offices, trois vues, publication groupée ; chaque choix est enregistré aussitôt."""

from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, prefetch_related_objects
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.timezone import localdate, now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.cache import never_cache

from planning import avis
from planning.masse import selectionner
from planning.models import Office, Poste, TypeOffice, prepare_programmes
from socle.droits import journaliser
from socle.emails import mail_configure
from socle.langues import plus_tard
from socle.models import Notification

from .forms import MakerForm
from .models import Moment, Programme, ProgrammeType, Temps
from .programme import Acces, contexte_lectures, depart, enregistrer, jour_liturgique, lues, messes_entieres, poser_messe, saison_du_jour, voisins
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


def etats(offices):
    """Note sur chaque office ses lignes (`lignes`) et où en est son programme (`etat`, `pret` à publier)."""
    prefetch_related_objects(offices, "programmepdf", "programme__ligne_set__moment", "programme__ligne_set__chant")
    for o in offices:
        programme = getattr(o, "programme", None)
        o.lignes = list(programme.ligne_set.all()) if programme else []
        o.version = programme.version if programme else 0
        o.pret = False
        if getattr(o, "programmepdf", None):
            o.etat = _("PDF envoyé à la place")
        elif programme and programme.publie:
            o.etat = _("Déjà publié")
        elif not any(x.chant for x in o.lignes):
            o.etat = _("Aucun chant")
        else:
            o.etat, o.pret = _("Brouillon"), True
    return offices


def tableau(offices):
    """[(moment, [les lignes de chaque office])] : les moments des trames et des programmes, chacun gardant sa place dans sa suite."""
    trames = ProgrammeType.objects.filter(type__in={o.type_id for o in offices})
    noms = []
    for suite in [[str(m) for m in t.moments] for t in trames] + [[x.nom_moment for x in o.lignes] for o in offices]:
        rang = 0
        for nom in suite:
            if nom not in noms:
                noms.insert(rang, nom)
            rang = noms.index(nom) + 1
    return [(nom, [[x for x in o.lignes if x.nom_moment == nom] for o in offices]) for nom in noms]


def vue_choisie(request, nom_gabarit, contexte):
    """Rend la page avec la vue (`single`, `list` ou `grid`) demandée ou retenue, comme sur l'écran des rôles."""
    cookie = f"maker_vue_{request.user.pk}"
    voulue = request.GET.get("view")
    vue = voulue or request.COOKIES.get(cookie)
    if nom_gabarit.endswith("tableau.html"):
        vue = "grid"
    elif vue != "list":  # un office ouvert depuis le tableau s'affiche seul
        vue = "single"
    reponse = render(request, nom_gabarit, contexte | {"vue": vue})
    if voulue in ("single", "list", "grid"):
        reponse.set_cookie(cookie, voulue, max_age=365 * 86400, httponly=True, samesite="Lax", secure=settings.SESSION_COOKIE_SECURE)
    return reponse


def sans_vue(demande):
    """La demande d'offices, sans le choix de vue : les liens ne doivent pas le réimposer."""
    copie = demande.copy()
    copie.pop("view", None)
    return copie.urlencode()


@never_cache
def maker(request):
    """Choix des offices ; une fois faits, ouvre le premier. La liste voyage dans l'adresse."""
    if not prepare_programmes(request.user):
        raise PermissionDenied
    choisi = "o" in request.GET or "from" in request.GET
    if choisi and (offices := offices_maker(request.user, request.GET)):
        if (request.GET.get("view") or request.COOKIES.get(f"maker_vue_{request.user.pk}")) == "grid":
            etats(offices)
            contexte = {"offices": offices, "rangees": tableau(offices), "premier": offices[0], "demande": sans_vue(request.GET)}
            return vue_choisie(request, "repertoire/maker_tableau.html", contexte)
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
            Office.objects.filter(pk=acces.office.pk).update(note_reunion=request.POST["meeting"].replace("\0", "").strip()[:5000])
            return HttpResponse(_("Enregistré."))
        try:
            lignes = lues(request.POST)
        except ValueError:
            return HttpResponseBadRequest()
        if "mass" in request.POST:  # rend les lignes ; la page les enregistre comme tout autre choix
            poses, laisses, absents = poser_messe(lignes, request.POST["mass"].replace("\0", ""), "replace" in request.POST)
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
        "demande": sans_vue(request.GET),
        "premier": acces.office,
        "offices": etats(offices),
        "rang": None if rang is None else rang + 1,
        "total": len(ids),
        "precedent": offices[rang - 1] if rang else None,
        "suivant": offices[rang + 1] if rang is not None and rang + 1 < len(ids) else None,
    }
    return vue_choisie(request, "repertoire/maker_office.html", contexte)


def publier_ensemble(acteur, offices):
    """Publie les programmes, puis une seule notification par personne, qui liste ses offices. Renvoie celles qui sont parties."""
    par_personne = {}
    for o in offices:
        journaliser(acteur, gettext_lazy("Publication : programme"), plus_tard(o.resume), module="repertoire")
        if o.publie and o.fin > now():  # comme `avis.avertir` : un office en brouillon ou passé n'annonce rien
            for p in o.poste_set.exclude(personne=None).select_related("personne"):
                if p.personne != acteur:
                    par_personne.setdefault(p.personne, {})[o.pk] = o
    return Notification.objects.envoyer(
        Notification(
            destinataire=personne,
            genre=Notification.Genre.REPERTOIRE,
            echeance=min(o.debut for o in siens.values()),
            texte=plus_tard(lambda liste=list(siens.values()): _("Programme des chants publié : %s") % " ; ".join(o.resume() for o in liste)),
            lien=reverse("office", args=list(siens)) if len(siens) == 1 else reverse("accueil"),
        )
        for personne, siens in par_personne.items()
    )


@never_cache
def maker_publier(request):
    """Récapitulatif d'une réunion : les programmes cochés sont publiés ensemble."""
    if not prepare_programmes(request.user):
        raise PermissionDenied
    offices = etats(offices_maker(request.user, request.GET))
    if request.method == "POST":
        coches, faits, changes = set(request.POST.getlist("p")), [], []
        for o in offices:
            version = next((v for pk, _sep, v in (c.partition(":") for c in coches) if pk == str(o.pk)), None)
            if version is None or not Acces(o, request.user).compose:
                continue
            brouillon = Programme.objects.filter(office=o, publie=False, office__programmepdf=None)
            # Version affichée exigée : un programme modifié depuis n'est pas publié sans avoir été revu.
            if o.pret and version == str(o.version) and brouillon.filter(version=o.version).update(publie=True, version=F("version") + 1):
                faits.append(o)
            else:
                changes.append(o)
        partis = publier_ensemble(request.user, faits)
        if faits:
            n = len(faits)
            messages.success(request, ngettext("%d programme publié.", "%d programmes publiés.", n) % n)
        if changes:
            messages.warning(request, _("Non publié, modifié entre-temps : %s.") % " ; ".join(o.resume() for o in changes))
        if partis and not mail_configure():
            messages.warning(request, _("Dans l'application seulement : l'envoi d'e-mails n'est pas réglé."))
        elif partis:

            def envoyer():
                if echecs := avis.envoyer_par_mail(partis, gettext_lazy("Programmes des chants"), gettext_lazy("Voir les programmes")):
                    messages.warning(request, _("E-mail non envoyé, avis visible dans l'application : %s.") % ", ".join(map(str, echecs)))

            transaction.on_commit(envoyer)
        return redirect(request.get_full_path())
    return render(request, "repertoire/maker_publier.html", {"offices": offices, "demande": sans_vue(request.GET), "prets": any(o.pret for o in offices)})
