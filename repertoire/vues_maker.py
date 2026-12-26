"""« Préparer les programmes » (réunions) : choix des offices, Composer, Liste et Récapitulatif (publication groupée) ; chaque choix est enregistré aussitôt."""

from calendar import Calendar
from datetime import timedelta
from types import SimpleNamespace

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
from planning.charge import debut_semaine
from planning.filtres import FiltreOffices
from planning.liturgie import ANTICIPEE, genres
from planning.masse import selectionner
from planning.models import Office, Poste, prepare_programmes
from socle.droits import journaliser
from socle.emails import mail_configure
from socle.langues import plus_tard
from socle.models import Instance, Notification

from .models import Ligne, Moment, Programme, ProgrammeType, Temps, relier
from .programme import Acces, contexte_lectures, depart, enregistrer, jour_liturgique, lues, messes_entieres, poser_messe, saison_du_jour, voisins
from .views import composeur, preparer


def offices_maker(personne, demande, form=None):
    """Offices à venir, dans l'ordre : ceux cochés dans le planning (`o`), sinon ceux de la barre de filtres (`form`).

    Uniquement ceux que la personne peut composer (mêmes droits que `Acces.compose`)."""
    if "o" in demande:
        offices = Office.objects.filter(pk__in=[o.pk for o in selectionner(personne, demande.getlist("o"), bool(demande.get("series")))])
    else:
        form = form or FiltreOffices(demande)
        if not form.is_valid():
            return []
        d = form.cleaned_data
        offices = Office.objects.visibles(personne).filter(debut__date__range=(d["du"], d["au"]), **form.type_ou_groupe())
    if not personne.has_perm("repertoire.composer_programmes"):
        offices = offices.filter(pk__in=Poste.objects.filter(personne=personne, fonction__compose=True).values("office"))
    offices = list(offices.filter(annule=False, fin__gt=now()).select_related("type", "lieu").order_by("debut", "pk"))
    return offices if "o" in demande else form.selon_les_jours(offices)


def a_preparer(request, ouvert=None):
    """(barre de filtres, offices qu'elle retient) ; sans barre pour des offices cochés dans le planning. `ouvert` : l'office affiché, gardé même complet."""
    form = None if "o" in request.GET else FiltreOffices(request.GET)
    offices = etats(offices_maker(request.user, request.GET, form))
    if form and form.masquer:
        offices = [o for o in offices if not o.complet or o == ouvert]
    return form, offices


def etats(offices):
    """Note sur chaque office ses lignes (`lignes`) et où en est son programme (`etat`, `pret` à publier).

    Pour l'écran : `statut`, moments remplis (`faits` sur `moments`), et `complet` : chaque moment a un chant ou un texte, ou un PDF remplace tout."""
    prefetch_related_objects(offices, "programmepdf", "programme__ligne_set__moment", "programme__ligne_set__chant")
    for o in offices:
        programme = getattr(o, "programme", None)
        o.lignes = relier(list(programme.ligne_set.all())) if programme else []
        o.version = programme.version if programme else 0
        o.pret = False
        pdf = getattr(o, "programmepdf", None)
        o.moments, o.faits = len({x.nom_moment for x in o.lignes}), len({x.nom_moment for x in o.lignes if x.remplie})
        o.complet = bool(pdf or o.moments and o.faits == o.moments)
        o.statut = "pdf" if pdf else "publie" if programme and programme.publie else "fini" if o.complet else "partiel" if o.faits else "vide"
        if pdf:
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


def prevoir(offices):
    """Récapitulatif : un office jamais préparé montre les moments que son type prévoit ce jour-là (voir `programme.depart`)."""
    neufs = [o for o in offices if getattr(o, "programme", None) is None]
    trames = ProgrammeType.objects.filter(type__in={o.type_id for o in neufs}).prefetch_related("lignetype_set__moment")
    trames = {t.type_id: t for t in trames}
    for o, genre in zip(neufs, genres(neufs)):
        if trame := trames.get(o.type_id):
            o.lignes = relier([Ligne(moment=x.moment) for x in trame.lignetype_set.all() if x.prevu(*genre)])
    return offices


def chants_par_moment(lignes):
    """{nom du moment: ses chants}, pour les rappels que `maker.js` pose sous le moment visé."""
    par_moment = {}
    for x in lignes:
        par_moment.setdefault(x.nom_moment, []).append(str(x.chant))
    return {nom: ", ".join(chants) for nom, chants in par_moment.items()}


def vue_choisie(request, nom_gabarit, contexte):
    """Rend la page avec la vue (`single` ou `list`) demandée ou retenue, comme sur l'écran des rôles."""
    cookie = f"maker_vue_{request.user.pk}"
    voulue = request.GET.get("view")
    vue = voulue or request.COOKIES.get(cookie)
    if vue != "list":
        vue = "single"
    reponse = render(request, nom_gabarit, contexte | {"vue": vue, "menu_replie": vue == "single"})
    if voulue in ("single", "list"):
        reponse.set_cookie(cookie, voulue, max_age=365 * 86400, httponly=True, samesite="Lax", secure=settings.SESSION_COOKIE_SECURE)
    return reponse


def sans_vue(demande):
    """La demande d'offices, sans le choix de vue ni le moment visé : les liens ne doivent pas les réimposer."""
    copie = demande.copy()
    copie.pop("view", None)
    copie.pop("moment", None)
    return copie.urlencode()


@never_cache
def maker(request):
    """Ouvre le premier office à préparer. Le choix des offices voyage dans l'adresse."""
    if not prepare_programmes(request.user):
        raise PermissionDenied
    contexte = {"demande": sans_vue(request.GET)}
    form, offices = a_preparer(request)
    if offices:
        adresse = f"{reverse('maker_office', args=[offices[0].pk])}?{request.GET.urlencode()}"
        # Un filtre changé alors qu'aucun office n'était ouvert : la page entière doit changer, pas seulement la liste.
        return HttpResponse(headers={"HX-Redirect": adresse}) if "HX-Request" in request.headers else redirect(adresse)
    return vue_choisie(request, "repertoire/maker.html", contexte | {"form": form})


def similaires(acces):
    """Les autres offices du jour, du même type et de la même célébration, que la personne peut composer ; `rempli` : à ne pas écraser sans le dire.

    Ni messe anticipée (célébration d'un autre jour), ni programme masqué par un PDF."""
    office = acces.office
    if office.celebration == ANTICIPEE:
        return []
    memes = Office.objects.visibles(acces.titulaire).filter(
        type=office.type, annule=False, fin__gt=now(), debut__date=localdate(office.debut), programmepdf=None
    )
    memes = memes.exclude(pk=office.pk).exclude(celebration=ANTICIPEE).select_related("type", "lieu").order_by("debut", "pk")
    nom = jour_liturgique(office).nom
    offices = etats([o for o in memes if jour_liturgique(o).nom == nom and Acces(o, acces.titulaire).compose])
    for o in offices:
        o.publie_deja = bool(getattr(o, "programme", None) and o.programme.publie)
        o.rempli = o.publie_deja or any(x.remplie for x in o.lignes)
    return offices


def copier_sur(request, acces):
    """Recopie le programme enregistré sur les offices cochés (« pk:version affichée »)."""
    coches = dict(c.split(":", 1) for c in request.POST.getlist("similar") if ":" in c)
    source = acces.programme
    if not source or not any(x.remplie for x in relier(list(source.ligne_set.select_related("moment")))):
        messages.warning(request, _("Rien à copier : ce programme est vide."))
        return
    faits, changes = [], []
    for o in similaires(acces):
        if str(o.pk) not in coches:
            continue
        lignes = list(source.ligne_set.select_related("moment", "chant"))
        for x in lignes:
            x.pk, x._state.adding = None, True
        (faits if enregistrer(Acces(o, request.user), request.user, lignes, coches[str(o.pk)], False) else changes).append(o)
    if faits:
        messages.success(request, _("Programme copié : %s.") % " ; ".join(o.resume() for o in faits))
    if changes:
        messages.warning(request, _("Non copié, modifié entre-temps : %s.") % " ; ".join(o.resume() for o in changes))


@never_cache
@composeur
def maker_office(request, acces):
    version, erreur = str(acces.programme.version if acces.programme else 0), ""
    if request.method == "POST":
        if "meeting" in request.POST:  # notes de réunion : hors du programme, donc ni version ni avis
            Office.objects.filter(pk=acces.office.pk).update(note_reunion=request.POST["meeting"].replace("\0", "").strip()[:5000])
            return HttpResponse(_("Enregistré."))
        if "copy" in request.POST:
            copier_sur(request, acces)
            return redirect(request.get_full_path())
        try:
            lignes = lues(request.POST)
        except ValueError:
            return HttpResponseBadRequest()
        if "mass" in request.POST:  # rend les lignes ; la page les enregistre comme tout autre choix
            poses, laisses, absents = poser_messe(lignes, request.POST["mass"].replace("\0", ""), "replace" in request.POST)
            contexte = {"acces": acces, "lignes": preparer(lignes), "moments": Moment.par_etiquette()}
            return render(request, "repertoire/_maker_messe.html", contexte | {"poses": poses, "laisses": laisses, "absents": absents})
        recue = request.POST.get("version")
        # Jamais de publication ici : un brouillon ne prévient personne.
        fait = enregistrer(acces, request.user, lignes, recue, False)
        if "HX-Request" in request.headers:  # enregistrement d'un brouillon à chaque choix
            contexte = {"version": int(recue) + 1 if fait else recue, "conflit": not fait, "fait": fait, "oob": True}
            if fait:
                contexte["o"] = etats([Office.objects.get(pk=acces.office.pk)])[0]
            return render(request, "repertoire/_maker_etat.html", contexte)
        if fait:  # programme publié : envoi explicite, qui prévient comme l'écran de composition
            messages.success(request, _("Programme enregistré."))
            return redirect(request.get_full_path())
        erreur = _("Quelqu'un a modifié ce programme entre-temps. Enregistrer de nouveau remplacera ses changements.")
    else:
        lignes = depart(acces)
    form, offices = a_preparer(request, acces.office)
    ici = (acces.office.debut, acces.office.pk)  # l'office ouvert peut être hors des filtres
    avant, apres = [o for o in offices if (o.debut, o.pk) < ici], [o for o in offices if (o.debut, o.pk) > ici]
    instance = Instance.objects.get()
    for o in offices:
        o.semaine = debut_semaine(localdate(o.debut), instance)
    proches = voisins(acces)
    contexte = contexte_lectures(acces) | {
        "acces": acces,
        "office": acces.office,
        "jour": jour_liturgique(acces.office),
        "temps": Temps.Saison(saison_du_jour(acces.office)).label,
        "voisins": proches,
        "chants_voisins": [chants_par_moment(chants) for _titre, _p, chants in proches],
        "messes": messes_entieres(),
        "similaires": similaires(acces),
        "programme": acces.programme,
        "brouillon": not (acces.programme and acces.programme.publie),
        "version": version,
        "lignes": preparer(lignes),
        "moments": Moment.par_etiquette(),
        "erreur": erreur,
        "form": form,
        "demande": sans_vue(request.GET),
        "premier": acces.office,
        "o": etats([acces.office])[0],
        "offices": offices,
        "rang": len(avant) + 1 if acces.office in offices else None,
        "total": len(offices),
        "precedent": avant[-1] if avant else None,
        "suivant": apres[0] if apres else None,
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


def finis(personne, offices):
    """Parmi ces offices, ceux dont le programme est terminé (chaque moment rempli), en brouillon, et publiable par la personne."""
    offices = Office.objects.filter(pk__in=[o.pk for o in offices]).select_related("type", "lieu").order_by("debut", "pk")
    return [o for o in etats(list(offices)) if o.pret and o.complet and Acces(o, personne).compose]


def publier_brouillon(o):
    """Faux si le programme a changé depuis `etats`."""
    brouillon = Programme.objects.filter(office=o, publie=False, office__programmepdf=None, version=o.version)
    return brouillon.update(publie=True, version=F("version") + 1)


def annoncer(request, faits):
    """Après publication : avis groupés, e-mails et messages à l'écran."""
    partis = publier_ensemble(request.user, faits)
    if faits:
        n = len(faits)
        messages.success(request, ngettext("%d programme publié.", "%d programmes publiés.", n) % n)
    if partis and not mail_configure():
        messages.warning(request, _("Dans l'application seulement : l'envoi d'e-mails n'est pas réglé."))
    elif partis:

        def envoyer():
            if echecs := avis.envoyer_par_mail(partis, gettext_lazy("Programmes des chants"), gettext_lazy("Voir les programmes")):
                messages.warning(request, _("E-mail non envoyé, avis visible dans l'application : %s.") % ", ".join(map(str, echecs)))

        transaction.on_commit(envoyer)


def calendrier(du, au, lignes):
    """[(premier du mois, semaines de (jour ou None, lignes))] pour les mois de la période."""
    par_jour = {}
    for l in lignes:
        par_jour.setdefault(localdate(l.office.debut), []).append(l)
    mois, m = [], du.replace(day=1)
    while m <= au:
        semaines = Calendar().monthdatescalendar(m.year, m.month)
        mois.append((m, [[(j, par_jour.get(j, [])) if j.month == m.month else (None, []) for j in s] for s in semaines]))
        m = (m + timedelta(days=31)).replace(day=1)
    return mois


@never_cache
def maker_agenda(request):
    """Choix des offices à préparer sur un agenda mensuel, jamais de passé. Sans période : le mois en cours."""
    if not prepare_programmes(request.user):
        raise PermissionDenied
    demande = request.GET.copy()
    coches = set(demande.pop("o", []))
    if "from" not in demande:
        demande.setdefault("month", f"{localdate():%Y-%m}")
    form = FiltreOffices(demande)
    offices = etats(offices_maker(request.user, demande, form))
    if form.masquer:
        offices = [o for o in offices if not o.complet]
    contexte = {"form": form, "offices": offices, "coches": coches}
    if form.is_valid():
        premier = form.cleaned_data["du"].replace(day=1)
        contexte |= {
            "mois": calendrier(form.cleaned_data["du"], form.cleaned_data["au"], [SimpleNamespace(office=o) for o in offices]),
            "mois_precedent": (premier - timedelta(days=1)).strftime("%Y-%m") if premier > localdate() else "",
            "mois_suivant": (premier + timedelta(days=31)).strftime("%Y-%m"),
        }
    return render(request, "repertoire/maker_agenda.html", contexte)


def regrouper(offices):
    """Récapitulatif : une colonne pour les offices similaires (voir `similaires`) au programme et à l'état identiques.

    Rend le premier office de chaque groupe, qui les porte tous (`groupe`)."""
    groupes = {}
    for o in offices:
        cle = o.pk
        if o.celebration != ANTICIPEE and o.statut != "pdf":
            lignes = tuple((x.nom_moment, x.chant_id, x.partition_id, x.texte, x.source and x.source.nom_moment) for x in o.lignes)
            cle = (localdate(o.debut), o.type_id, str(jour_liturgique(o).nom), o.statut, o.pret, lignes)
        groupes.setdefault(cle, []).append(o)
    for groupe in groupes.values():
        groupe[0].groupe = groupe
    return [g[0] for g in groupes.values()]


@never_cache
def maker_publier(request):
    """Récapitulatif (moments par office), seule page d'où publier : les programmes cochés partent ensemble."""
    if not prepare_programmes(request.user):
        raise PermissionDenied
    form = None if "o" in request.GET else FiltreOffices(request.GET, duree=7)
    offices = etats(offices_maker(request.user, request.GET, form))  # complets compris : c'est d'ici qu'on publie
    if request.method == "POST":
        coches = {c for groupe in request.POST.getlist("p") for c in groupe.split(",")}  # une case par groupe
        faits, changes = [], []
        for o in offices:
            version = next((v for pk, _sep, v in (c.partition(":") for c in coches) if pk == str(o.pk)), None)
            if version is None or not Acces(o, request.user).compose:
                continue
            # Version affichée exigée : un programme modifié depuis n'est pas publié sans avoir été revu.
            if o.pret and version == str(o.version) and publier_brouillon(o):
                faits.append(o)
            else:
                changes.append(o)
        annoncer(request, faits)
        if changes:
            messages.warning(request, _("Non publié, modifié entre-temps : %s.") % " ; ".join(o.resume() for o in changes))
        return redirect(request.get_full_path())
    offices = regrouper(prevoir(offices))
    rangees = tableau(offices)
    contexte = {"vue": "recap", "form": form, "demande": sans_vue(request.GET), "offices": offices, "rangees": rangees}
    contexte |= {"premier": offices[0] if offices else None, "prets": any(o.pret for o in offices)}
    return render(request, "repertoire/maker_publier.html", contexte)
