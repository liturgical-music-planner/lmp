import re
import tempfile
from copy import copy
from datetime import timedelta
from itertools import groupby
from operator import itemgetter
from pathlib import Path

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Count, F, IntegerField, OuterRef, Prefetch, Subquery, Value, When, prefetch_related_objects
from django.db.models.functions import Cast
from django.forms import modelform_factory
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import get_conditional_response
from django.utils.timezone import localdate, now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import ngettext
from django.views.decorators.cache import cache_control, never_cache
from django.views.decorators.http import require_GET, require_POST

from planning.filtres import ProgrammesForm, dimanches_et_fetes, filtre_offices
from planning.models import Office, Poste, TypeOffice
from planning.noms import simple
from socle.droits import journaliser, titulaires
from socle.journal import differences, inscrire
from socle.langues import langue_commune, plus_tard
from socle.models import Instance, Journal, Notification
from socle.forms import Pastilles
from socle.views import droit, formulaire, ranger, retenir, supprimer

from . import export, importation
from .forms import ChantForm, ChantFusionForm, ExportForm, ImportForm, MomentForm, PartitionForm, ProgrammePdfForm, RecueilForm, RecueilPdfForm, RecueilPersonnaliseForm, ReferenceForm, saison_de
from .langues import afficher
from .paroles import FILE, relever
from .models import Chant, ChantRecueil, Depot, Etiquette, Import, Lectures, Ligne, LigneType, Moment, Partition, Programme, ProgrammePdf, ProgrammeType, Recueil, RecueilPersonnalise, Reference, Temps, avec_extraits, indispensables, relayer
from .feuille_chants import feuille_chants
from .livret import livret, programmes, recueil_personnalise
from .pdf import assembler, controler, couverture, feuille, pages
from .pdf import pages as pages_de
from .programme import (
    adaptables,
    adapter,
    Acces,
    LIBRE,
    avec_acces,
    contexte_lectures,
    copiables,
    depart,
    enregistrer,
    jour_liturgique,
    lues,
    partition_commune,
    prevenir,
    remplir_lectures,
    temps_du_jour,
)


def nombre(texte):
    """Identifiant reçu dans une adresse : rien d'autre qu'un nombre."""
    return int(texte) if texte and texte.isdecimal() and len(texte) < 10 else None


# Chants


GROUPES = {"mass": "messe", "moment": "moments", "season": "temps", "book": "reference__recueil", "language": "langue"}


def en_groupes(liste, groupe, seul=None):
    """[((rang, intertitre), pk)] : les groupes, puis le tri de `liste` ; un chant figure dans chacun des siens, sans valeur en dernier. `seul` : la valeur filtrée, seul groupe montré."""
    pks = list(liste.values_list("pk", flat=True))
    valeurs = {}
    for pk, v in Chant.objects.filter(pk__in=pks).values_list("pk", GROUPES[groupe]):
        for x in v.split(",") if groupe == "language" else [v]:
            if (x := x.strip() if isinstance(x, str) else x) and (not seul or x == seul):
                valeurs.setdefault(pk, set()).add(x)
    toutes = set().union(*valeurs.values())
    if modele := {"moment": Moment, "season": Temps, "book": Recueil}.get(groupe):
        noms = {o.pk: str(o) for o in modele.objects.all() if o.pk in toutes}  # dans leur ordre
    else:
        noms = {v: afficher(v) if groupe == "language" else v for v in toutes}
        noms = dict(sorted(noms.items(), key=lambda n: simple(n[1])))
    membres = {v: [] for v in [*noms, None]}
    for pk in pks:
        for v in valeurs.get(pk, [None]):
            membres[v].append(pk)
    sans = {"mass": _("Sans ordinaire de messe"), "moment": _("Sans moment"), "season": _("Sans temps liturgique"), "book": _("Sans recueil"), "language": _("Sans langue")}
    return [((rang, noms.get(v, sans[groupe])), pk) for rang, v in enumerate(membres) for pk in membres[v]]


@droit("repertoire.voir_partitions")
def chants(request):
    retenir(request)
    q = request.GET.get("q", "").strip()[:200]
    moment, temps = nombre(request.GET.get("moment")), nombre(request.GET.get("season"))
    archives = request.GET.get("archived") == "1"
    liste = Chant.objects.filter(archive=archives).chercher(q).avec_usage().avec_partition()
    tri = {"usage": "usage", "reference": "reference", "shelfmark": "cote"}.get(request.GET.get("sort"), "")
    if tri == "usage":  # d'abord les chants oubliés
        liste = liste.order_by(F("derniere").asc(nulls_first=True), "titre", "pk")
    elif tri == "reference":  # sigle puis numéro (numérique si possible) de la plus petite des références du chant ; sans référence en dernier
        premiere = Reference.objects.filter(chant=OuterRef("pk")).annotate(
            n=Case(When(numero__regex=r"^[0-9]{1,9}$", then=Cast("numero", IntegerField())), default=None)
        ).order_by("recueil__sigle", F("n").asc(nulls_last=True), "numero")
        liste = liste.annotate(r_sigle=Subquery(premiere.values("recueil__sigle")[:1]), r_n=Subquery(premiere.values("n")[:1]), r_num=Subquery(premiere.values("numero")[:1]))
        liste = liste.order_by(F("r_sigle").asc(nulls_last=True), F("r_n").asc(nulls_last=True), "r_num", "titre", "pk")
    elif tri == "cote":  # sans cote en dernier
        liste = liste.annotate(cote_vide=Case(When(cote="", then=1), default=0)).order_by("cote_vide", "cote", "titre", "pk")
    if moment:
        liste = liste.filter(moments=moment)
    if temps:
        liste = liste.filter(temps=temps)
    sans = request.GET.get("missing") == "1"
    if sans:
        liste = liste.filter(partition_prete=False)
    adresse = request.GET.copy()
    adresse.pop("page", None)
    groupe = request.GET.get("group") if request.GET.get("group") in GROUPES else ""
    complets = liste.prefetch_related("moments", "temps", "reference_set__recueil")
    if groupe:  # la pagination compte les lignes affichées, répétitions comprises
        page = Paginator(en_groupes(liste, groupe, {"moment": moment, "season": temps}.get(groupe)), 50).get_page(request.GET.get("page"))
        fiches = {c.pk: c for c in complets.filter(pk__in=[pk for _g, pk in page])}
        groupes = [(g[1], [fiches[pk] for _g, pk in lignes]) for g, lignes in groupby(page, key=itemgetter(0))]
        avec_extraits(fiches.values(), q)
        total = liste.count()
    else:
        page = Paginator(complets, 50).get_page(request.GET.get("page"))
        page.object_list = avec_extraits(page.object_list, q)
        groupes = [("", page.object_list)] if page.object_list else []
        total = page.paginator.count
    contexte = {
        "page": page,
        "groupes": groupes,
        "groupe": groupe,
        "total": total,
        "q": q,
        "moment": moment,
        "temps": temps,
        "archives": archives,
        "sans": sans,
        "tri": tri,
        "moments": Moment.par_etiquette(),
        "tous_temps": Temps.objects.all(),
        "persos": RecueilPersonnalise.objects.all(),
        "filtres": adresse.urlencode(),
    }
    return render(request, "repertoire/chants.html", contexte)


def chant(request, pk):
    """Aussi ouvert, sans droit sur le répertoire, aux personnes dont un programme contient ce chant."""
    objet = get_object_or_404(Chant.objects.visibles(request.user).avec_usage(), pk=pk)
    partitions = list(objet.partition_set.visibles(request.user).select_related("reference__recueil").prefetch_related("fonctions"))
    modifiables = set(objet.partition_set.modifiables(request.user).values_list("pk", flat=True))
    for p in partitions:
        p.modifiable = p.pk in modifiables
    contexte = {
        "chant": objet,
        "references": objet.reference_set.select_related("recueil"),
        "partitions": [p for p in partitions if p.etat == Partition.Etat.PUBLIEE],
        "miennes": [p for p in partitions if p.etat != Partition.Etat.PUBLIEE and p.proprietaire_id == request.user.pk],
        "choix_defaut": request.user.has_perm("repertoire.gerer_repertoire") and sum(p.etat == Partition.Etat.PUBLIEE for p in partitions) > 1,
        "retour": request.session.get("retour") or reverse("chants"),
    }
    return render(request, "repertoire/chant.html", contexte)


@droit("repertoire.gerer_repertoire")  # avant la méthode : 403 sans ce droit, quelle qu'elle soit
@require_GET
def exporter(request):
    """Filtres et nombre de chants retenus ; avec `download`, le zip (voir `export`)."""
    form = ExportForm(request.GET)
    chants = form.chants() if form.is_valid() else Chant.objects.none()
    nombre_retenu = chants.count()
    if "download" in request.GET and nombre_retenu:
        sortie = tempfile.TemporaryFile()  # sur disque : les recueils scannés pèsent lourd
        try:
            export.ecrire(sortie, chants)
        except FileNotFoundError as erreur:
            sortie.close()
            messages.error(request, _("Export impossible : le fichier %s manque sur le serveur.") % Path(erreur.filename).name)
        except export.TropGros:
            sortie.close()
            messages.error(request, _("Export trop gros pour être importé : 2 Go et 10 000 fichiers au plus. Réduisez la sélection avec les filtres et exportez en plusieurs fois."))
        else:
            sortie.seek(0)
            return FileResponse(sortie, as_attachment=True, filename=f"repertoire-{localdate():%Y-%m-%d}.zip")
    contexte = {"form": form, "nombre": nombre_retenu}
    return render(request, "repertoire/exporter.html", contexte)


@droit("repertoire.gerer_repertoire")
def importer(request):
    """Envoi du zip, gardé jusqu'à la confirmation, et historique."""
    form = ImportForm(request.POST or None, request.FILES or None)
    if form.is_valid():
        Import.objects.filter(auteur=request.user, fait_le=None).delete()  # celui qu'on n'a pas confirmé
        fichier = form.cleaned_data["fichier"]
        return redirect("import", Import.objects.create(auteur=request.user, nom=fichier.name[:200], fichier=fichier).pk)
    contexte = {"form": form, "imports": Import.objects.select_related("auteur"), "retour": reverse("chants")}
    return render(request, "repertoire/importer.html", contexte)


@transaction.non_atomic_requests  # voir `importation.ajouter`
@droit("repertoire.gerer_repertoire")
def importer_verifier(request, pk):
    """Ce que l'import ajoutera, puis sa confirmation ; une fois fait, ce qu'il a ajouté."""
    objet = get_object_or_404(Import, pk=pk)
    contexte = {"objet": objet, "retour": reverse("repertoire_importer")}
    if objet.fait_le:
        contexte["chants"] = Chant.objects.filter(pk__in=list(objet.contenu.get("chants", {})))
        return render(request, "repertoire/import.html", contexte)
    try:
        if request.method == "POST":
            if fait := importation.ajouter(pk):
                texte = ngettext("%d chant ajouté", "%d chants ajoutés", fait.nombre) % fait.nombre
                journaliser(request.user, gettext_lazy("Import du répertoire"), fait, texte, module="repertoire")
                messages.success(request, f"{texte}.")
            return redirect("import", pk)
        with objet.fichier.open() as fichier, importation.ouvrir(fichier) as archive:
            plan = importation.analyser(importation.lire(archive))
        contexte |= {"plan": plan, "ajouts": [
            (titre, fiches)
            for titre, fiches in (
                (_("Recueils à ajouter"), [f"{f['sigle']} – {f['nom']}" for f, ici in plan["recueils"] if not ici]),
                (_("Recueils d'ici, reconnus à leur sigle"), [f"{ici.sigle} – {ici.nom}" for _f, ici in plan["recueils"] if ici]),
                (_("Moments à ajouter"), [f["nom"] for f, ici in plan["moments"] if not ici]),
                (_("Temps liturgiques à ajouter"), [f["nom"] for f, ici in plan["temps"] if not ici]),
            )
            if fiches
        ]}  # fmt: skip
    except ValidationError as e:
        messages.error(request, _("Rien n'a été ajouté. %s") % " ".join(e.messages))
    except FileNotFoundError:
        messages.error(request, _("Le fichier envoyé n'est plus sur le serveur : abandonnez cet import, puis recommencez."))
    return render(request, "repertoire/import.html", contexte)


@droit("repertoire.gerer_repertoire")
def import_supprimer(request, pk):
    objet = get_object_or_404(Import, pk=pk)
    if request.method == "POST":
        fait, gardes = objet.fait_le, importation.defaire(objet)
        if fait:
            texte = _("Chants gardés, car utilisés ou modifiés depuis : %s.") % ", ".join(f"« {c} »" for c in gardes) if gardes else ""
            journaliser(request.user, gettext_lazy("Suppression d'un import du répertoire"), objet, texte, module="repertoire")
            messages.success(request, " ".join(t for t in (_("Import supprimé."), texte) if t))
        return redirect("repertoire_importer")
    detail = ""
    if objet.fait_le:
        intacts, gardes = importation.trier(objet)
        n = len(intacts)
        detail = ngettext("%d chant sera supprimé, avec ses partitions.", "%d chants seront supprimés, avec leurs partitions.", n) % n
        if gardes:
            detail += " " + _("Chants gardés, car utilisés ou modifiés depuis : %s.") % ", ".join(f"« {c} »" for c in gardes)
    return render(request, "socle/supprimer.html", {"objet": objet, "retour": reverse("import", args=[pk]), "detail": detail})


@droit("repertoire.gerer_repertoire")
def chant_creer(request):
    form = ChantForm(request.POST or None, initial={"titre": request.GET.get("title", "")[:200]})
    doublons = []
    if form.is_valid():
        doublons = [] if request.POST.get("malgre") else form.ressemblants()
        if not doublons:
            objet = form.save()
            messages.success(request, _("Chant créé."))
            return redirect("chant", objet.pk)
    contexte = {"form": form, "titre": _("Nouveau chant"), "retour": reverse("chants"), "doublons": doublons}
    return render(request, "repertoire/chant_formulaire.html", contexte)


@droit("repertoire.gerer_repertoire")
def chant_modifier(request, pk):
    form = ChantForm(request.POST or None, instance=get_object_or_404(Chant, pk=pk))
    if form.is_valid():
        form.save()
        messages.success(request, _("Modifications enregistrées."))
        return redirect("chant", pk)
    return formulaire(request, form, _("Modifier un chant"), reverse("chant", args=[pk]))


# (personne, chant) : relevé en cours ou à relire. Un seul processus : un redémarrage l'oublie, on le relance.
RELEVES = {}


@never_cache
@droit("repertoire.gerer_repertoire")
def chant_paroles(request, pk):
    """Relève les paroles d'une partition, puis les propose à la relecture : rien n'est remplacé sans validation."""
    objet = get_object_or_404(Chant, pk=pk)
    partitions = list(objet.partition_set.visibles(request.user).filter(etat=Partition.Etat.PUBLIEE).select_related("reference__recueil"))
    cle = request.user.pk, pk
    if request.method == "POST":
        if "paroles" in request.POST:
            if texte := request.POST["paroles"].replace("\r\n", "\n").strip():
                objet.paroles, objet.paroles_relevees = texte, False
                objet.save(update_fields=["paroles", "paroles_relevees"])
                RELEVES.pop(cle, None)
                messages.success(request, _("Paroles enregistrées."))
                return redirect("chant", pk)
        else:
            p = next((p for p in partitions if str(p.pk) == request.POST.get("partition")), None)
            if p is None:
                raise Http404
            if cle not in RELEVES or RELEVES[cle].done():
                RELEVES[cle] = FILE.submit(relever, lambda: pages_de(p), True, objet.titre)
        return redirect("chant_paroles", pk)
    travail = RELEVES.get(cle)
    contexte = {
        "chant": objet,
        "partitions": partitions,
        "en_cours": travail is not None and not travail.done(),
        "releve": travail.result() if travail is not None and travail.done() else None,
        "titre": _("Relever les paroles"),
        "retour": reverse("chant", args=[pk]),
    }
    return render(request, "repertoire/chant_paroles.html", contexte)


@require_POST
@droit("repertoire.gerer_repertoire")
def chant_archiver(request, pk):
    """Archivé, un chant n'est plus proposé ; les programmes qui l'utilisent le gardent."""
    objet = get_object_or_404(Chant, pk=pk)
    objet.archive = request.POST.get("archive") == "1"
    objet.save(update_fields=["archive"])
    return redirect("chant", pk)


@droit("repertoire.gerer_repertoire")
def chant_fusionner(request, pk):
    objet = get_object_or_404(Chant, pk=pk)
    form = ChantFusionForm(request.POST or None, chant=objet)
    if form.is_valid():
        garde = form.cleaned_data["vers"]
        garde.absorber(objet)
        journaliser(request.user, gettext_lazy("Fusion : chant"), garde, gettext_lazy("Absorbe « %s »") % objet, module="repertoire")
        messages.success(request, _("Fiches fusionnées."))
        return redirect("chant", garde.pk)
    return formulaire(request, form, _("Fusionner « %s » avec une autre fiche") % objet, reverse("chant", args=[pk]))


@droit("repertoire.gerer_repertoire")
def chant_supprimer(request, pk):
    objet = get_object_or_404(Chant, pk=pk)
    if objet.partition_set.exclude(proprietaire=None).exclude(proprietaire=request.user).exists():
        messages.error(request, _("D'autres personnes ont déposé leur partition de ce chant : archivez-le plutôt."))
        return redirect("chant", pk)
    if request.method == "POST":
        return supprimer(request, objet, "chants")
    return supprimer(request, objet, reverse("chant", args=[pk]))


# Partitions


def servir(ouvrir, nom, telecharger=False, etendue=None):
    """Seul chemin vers un PDF déposé : le droit se vérifie avant d'appeler.

    `etendue` : en-tête `Range` de la demande, "" s'il manque ; le lecteur charge ainsi un gros fichier par morceaux.
    """
    try:
        contenu = ouvrir()
    except FileNotFoundError:
        raise Http404
    if etendue and (bornes := re.fullmatch(r"bytes=(\d{1,15})-(\d{0,15})", etendue)):
        total = contenu.size
        debut, fin = int(bornes[1]), min(int(bornes[2] or total - 1), total - 1)
        if debut > fin:
            contenu.close()
            return HttpResponse(status=416, headers={"Content-Range": f"bytes */{total}"})
        entetes = {"Content-Range": f"bytes {debut}-{fin}/{total}", "Content-Length": str(fin - debut + 1)}
        return StreamingHttpResponse(morceau(contenu, debut, fin), status=206, content_type="application/pdf", headers=entetes)
    entetes = {} if etendue is None else {"Accept-Ranges": "bytes"}
    return FileResponse(contenu, as_attachment=telecharger, filename=f"{nom}.pdf", content_type="application/pdf", headers=entetes)


def servir_feuille(request, pdf, premiere, derniere):
    """Une seule page, demandée par `?page=` : le lecteur montre ainsi un gros recueil sans l'attendre en entier."""
    n = nombre(request.GET["page"]) or 0
    if not 1 <= n <= derniere - premiere + 1:
        raise Http404
    n += premiere - 1
    marque = f'"{Path(pdf.name).stem}-{n}"'  # un fichier ne change jamais : remplacé, il change de nom
    if reponse := get_conditional_response(request, etag=marque):
        return reponse
    reponse = servir(lambda: feuille(pdf, n), n)
    reponse["ETag"] = marque
    return reponse


def morceau(contenu, debut, fin):
    with contenu:
        contenu.seek(debut)
        reste = fin - debut + 1
        while reste > 0 and (bloc := contenu.read(min(reste, 65536))):
            reste -= len(bloc)
            yield bloc


@cache_control(private=True, no_cache=True)
def partition(request, pk):
    objet = get_object_or_404(Partition.objects.visibles(request.user).select_related("chant", "reference__recueil"), pk=pk)
    if "page" in request.GET:
        r = objet.reference
        return servir_feuille(request, r.recueil.fichier, r.premiere, r.derniere) if r else servir_feuille(request, objet.fichier, 1, objet.pages)
    if objet.reference:
        return servir(lambda: assembler(pages(objet)), objet, "download" in request.GET)
    return servir(objet.fichier.open, objet, "download" in request.GET, request.headers.get("Range", ""))


def partition_creer(request, pk):
    """Pour tous avec le droit de gérer le répertoire, sinon (ou avec `?personal`) pour soi seul."""
    objet = get_object_or_404(Chant.objects.visibles(request.user), pk=pk)
    nouvelle = Partition(chant=objet)
    personnelle = "personal" in request.GET or not request.user.has_perm("repertoire.gerer_repertoire")
    if personnelle:
        nouvelle.proprietaire, nouvelle.etat = request.user, Partition.Etat.PERSONNELLE
    titre = _("Ma partition de « %s »") if personnelle else _("Partition de « %s »")
    return deposer(request, nouvelle, titre % objet)


@require_POST
@droit("repertoire.gerer_repertoire")
def partition_defaut(request, pk):
    """La partition du chant prise d'office (`defaut` à 0 : plus aucune). Une partition réservée ne peut pas l'être."""
    objet = get_object_or_404(Partition, pk=pk, etat=Partition.Etat.PUBLIEE, fonctions=None)
    Partition.objects.filter(chant=objet.chant_id).update(par_defaut=False)
    avant, objet.par_defaut = copy(objet), request.POST.get("defaut") == "1"
    Partition.objects.filter(pk=pk).update(par_defaut=objet.par_defaut)  # pas `save` : il relancerait le relevé des paroles
    with langue_commune():
        if detail := differences(avant, objet):
            inscrire(objet, _("Modification"), detail, Journal.Niveau.INFO)  # change ce que tout le monde reçoit
    return redirect("chant", objet.chant_id)


def partition_modifier(request, pk):
    objet = get_object_or_404(Partition.objects.modifiables(request.user), pk=pk)
    return deposer(request, objet, _("Modifier une partition"))


def deposer(request, objet, titre):
    form = PartitionForm(request.POST or None, request.FILES or None, instance=objet)
    if form.is_valid():
        annulee = objet.etat == Partition.Etat.DEMANDEE and "fichier" in form.changed_data
        if annulee:  # sinon, un fichier que personne n'a examiné pourrait être publié
            objet.etat = Partition.Etat.PERSONNELLE
        form.save()
        messages.success(request, _("Partition enregistrée."))
        if annulee:
            messages.warning(request, _("Le PDF a changé : la demande de publication est annulée. Proposez-le de nouveau si besoin."))
        return redirect("chant", objet.chant_id)
    return formulaire(request, form, titre, reverse("chant", args=[objet.chant_id]))


def usage_a_venir(partitions):
    """Avertissement avant de supprimer des partitions : les programmes les perdent."""
    n = Programme.objects.filter(office__fin__gte=now(), ligne__partition__in=partitions).distinct().count()
    texte = ngettext(
        "%d programme à venir utilise ce PDF et restera sans partition. Pour changer de fichier, choisissez plutôt « Modifier ».",
        "%d programmes à venir utilisent ce PDF et resteront sans partition. Pour changer de fichier, choisissez plutôt « Modifier ».",
        n,
    )
    return texte % n if n else ""


def retirer_partitions(request, objet, retour, partitions):
    """Supprime `objet`, et avec lui ces partitions, sauf si un chant déjà chanté n'en avait pas d'autre."""
    if seuls := indispensables(partitions):
        noms = ", ".join(f"« {c} »" for c in seuls[:3]) + ("…" if len(seuls) > 3 else "")
        texte = _("Déjà utilisée pour un office passé, et sans autre partition : %s. Remplacez-la avec « Modifier », ou ajoutez-en d'abord une autre.")
        messages.error(request, texte % noms)
        return redirect(retour)
    if request.method == "POST":
        relayer(partitions)
    return supprimer(request, objet, retour, usage_a_venir(partitions))


def partition_supprimer(request, pk):
    objet = get_object_or_404(Partition.objects.modifiables(request.user).filter(reference=None), pk=pk)
    return retirer_partitions(request, objet, reverse("chant", args=[objet.chant_id]), Partition.objects.filter(pk=pk))


@require_POST
def partition_proposer(request, pk):
    """Demander la publication de sa partition, ou y renoncer."""
    mienne = Partition.objects.exclude(etat=Partition.Etat.PUBLIEE).filter(proprietaire=request.user)
    objet = get_object_or_404(mienne, pk=pk)
    demande = request.POST.get("propose") == "1"
    if demande and objet.etat == Partition.Etat.PERSONNELLE:
        texte = plus_tard(lambda: _("%(personne)s propose une partition : %(partition)s") % {"personne": request.user, "partition": objet})
        genre = Notification.Genre.REPERTOIRE
        Notification.objects.envoyer(
            Notification(destinataire=p, texte=texte, lien=reverse("demandes"), genre=genre, importante=True)
            for p in titulaires("repertoire.publier_partitions")
            if p != request.user
        )
    objet.etat = Partition.Etat.DEMANDEE if demande else Partition.Etat.PERSONNELLE
    objet.save(update_fields=["etat"])
    return redirect("chant", objet.chant_id)


@droit("repertoire.publier_partitions")
def demandes(request):
    liste = Partition.objects.filter(etat=Partition.Etat.DEMANDEE).select_related("chant", "proprietaire", "reference__recueil")
    return render(request, "repertoire/demandes.html", {"demandes": liste})


@require_POST
@droit("repertoire.publier_partitions")
def partition_traiter(request, pk):
    objet = get_object_or_404(Partition.objects.select_for_update(of=["self"]), pk=pk)
    # `fichier` : celui qui était affiché, donc examiné.
    if objet.etat != Partition.Etat.DEMANDEE or request.POST.get("fichier") != objet.fichier.name:
        messages.warning(request, _("Cette demande a changé entre-temps : rien n'a été fait."))
        return redirect("demandes")
    accepte = request.POST.get("accepte") == "1"
    objet.etat = Partition.Etat.PUBLIEE if accepte else Partition.Etat.PERSONNELLE
    objet.save(update_fields=["etat"])
    motif = request.POST.get("motif", "").strip()[:300]
    texte = plus_tard(lambda: (_("Votre partition est publiée : %s") if accepte else _("Votre partition reste personnelle : %s")) % objet + (f" ({motif})" if motif else ""))
    if objet.proprietaire != request.user:
        lien = reverse("chant", args=[objet.chant_id])
        genre = Notification.Genre.REPERTOIRE
        Notification.objects.envoyer([Notification(destinataire=objet.proprietaire, texte=texte, lien=lien, genre=genre)])
    return redirect("demandes")


# Recueils


@droit("repertoire.voir_partitions")
def recueils(request):
    tri = request.GET.get("sort") if request.GET.get("sort") in ("abbreviation", "count") else ""
    q, categorie, scannes = request.GET.get("q", "").strip()[:200], request.GET.get("category", ""), request.GET.get("scanned") == "1"
    cherches = simple(q).split()

    def trouve(*textes):
        return all(mot in simple(" ".join(textes)) for mot in cherches)

    tous = Recueil.objects.select_related("annexe_de").annotate(nombre=Count("reference"))
    tous = tous.order_by(*{"abbreviation": ["sigle"], "count": ["-nombre", "nom"]}.get(tri, ["nom"]), "pk")
    liste = [r for r in tous if not r.annexe_de_id and trouve(r.nom, r.sigle, r.categorie) and categorie in ("", r.categorie) and (r.fichier or not scannes)]
    groupe = "category" if request.GET.get("group") == "category" else ""
    groupes = {}
    for r in liste:
        groupes.setdefault(r.categorie if groupe else "", []).append(r)
    groupes = sorted(groupes.items(), key=lambda g: (not g[0], simple(g[0])))  # sans catégorie en dernier
    if groupe:
        groupes = [(nom or _("Sans catégorie"), membres) for nom, membres in groupes]
    perso = RecueilPersonnalise.objects.annotate(nombre=Count("chantrecueil")).order_by("titre", "pk")
    contexte = {
        "groupes": groupes,
        "tri": tri,
        "groupe": groupe,
        "perso": [r for r in perso if trouve(r.titre, r.sous_titre, r.lieu)],
        "q": q,
        "categorie": categorie,
        "principaux": [r for r in tous if not r.annexe_de_id],
        "categories": sorted({r.categorie for r in tous if r.categorie}, key=simple),
        "scannes": scannes,
        "filtres": bool(categorie or scannes),  # sans objet pour les recueils personnalisés, alors masqués
        "vue": "list" if request.GET.get("view") == "list" else "images",
    }
    return render(request, "repertoire/recueils.html", contexte)


# Recueils personnalisés : mêmes droits que les recueils

CHANTS_MAX = 300  # par recueil personnalisé ; Django refuse plus de 1000 champs par envoi
RECUEIL_MAX = 200 * 1024 * 1024  # octets de PDF : tout est assemblé en mémoire


def poids(recueil, utilisateur):
    """Octets à assembler, estimés sans rien ouvrir : un extrait compte pour sa part du recueil, et une seule fois s'il est repris."""
    parts = {}
    choisies = Partition.objects.visibles(utilisateur).filter(chantrecueil__recueil=recueil, etat=Partition.Etat.PUBLIEE)
    for p in choisies.select_related("reference__recueil"):
        if r := p.reference:
            parts[r.recueil_id, r.premiere, r.derniere] = taille(r.recueil.fichier) * p.pages // max(r.recueil.pages, 1)
        else:
            parts[p.pk] = taille(p.fichier)
    return sum(parts.values())


@droit("repertoire.voir_partitions")
def recueil_perso(request, pk):
    objet = get_object_or_404(RecueilPersonnalise, pk=pk)
    retenir(request)
    contexte = {"recueil": objet, "lignes": objet.lignes(), "trop_lourd": poids(objet, request.user) > RECUEIL_MAX, "retour": reverse("recueils")}
    return render(request, "repertoire/recueil_perso.html", contexte)


@never_cache
@droit("repertoire.voir_partitions")
def recueil_perso_pdf(request, pk):
    objet = get_object_or_404(RecueilPersonnalise, pk=pk)
    if poids(objet, request.user) > RECUEIL_MAX:  # la page du recueil le dit
        return redirect("recueil_perso", pk)
    mode = "livret" if request.GET.get("mode") == "booklet" else "simple"
    return servir(lambda: recueil_personnalise(objet, request.user, mode), objet.titre, "download" in request.GET)


def ligne_perso(chant, choisies=None):
    """Une ligne du formulaire. `choisies` : partitions cochées ; None pour un ajout, qui coche la principale."""
    return lignes_perso([(chant, choisies)])[0]


def lignes_perso(choix):
    """`ligne_perso` de chaque (chant, partitions cochées), en quelques requêtes pour tout le recueil."""
    publiees = Partition.objects.filter(etat=Partition.Etat.PUBLIEE).select_related("reference__recueil").prefetch_related("fonctions")
    prefetch_related_objects([chant for chant, _choisies in choix], Prefetch("partition_set", publiees, "publiees"), "reference_set__recueil")
    lignes = []
    for chant, choisies in choix:
        principale = next((p for p in chant.publiees if not p.fonctions.all()), None)  # comme `partition_commune`
        if choisies is None:
            choisies = {principale.pk} if principale else set()
        lignes.append({"chant": chant, "partitions": chant.publiees, "principale": principale, "choisies": choisies})
    return lignes


@droit("repertoire.gerer_repertoire")
def recueil_perso_editer(request, pk=None):
    objet = get_object_or_404(RecueilPersonnalise, pk=pk) if pk else RecueilPersonnalise()
    form = RecueilPersonnaliseForm(request.POST or None, instance=objet)
    if request.method == "POST":
        ids = list(dict.fromkeys(n for n in map(nombre, request.POST.getlist("chant")) if n))
        trouves = Chant.objects.in_bulk(ids)
        cochees = {nombre(v) for v in request.POST.getlist("score")}
        lignes = lignes_perso([(trouves[n], cochees) for n in ids if n in trouves])
        if len(lignes) > CHANTS_MAX:
            form.add_error(None, _("%d chants au plus par recueil : retirez-en, ou partagez-le en deux recueils.") % CHANTS_MAX)
        if form.is_valid():
            with transaction.atomic():
                objet = form.save()
                objet.chantrecueil_set.all().delete()
                for ordre, x in enumerate(lignes, 1):
                    ligne = ChantRecueil.objects.create(recueil=objet, ordre=ordre, chant=x["chant"])
                    ligne.partitions.set([p for p in x["partitions"] if p.pk in cochees])
            messages.success(request, _("Recueil enregistré."))
            return redirect("recueil_perso", objet.pk)
    else:
        lignes = lignes_perso([(x.chant, {p.pk for p in x.partitions_choisies}) for x in objet.lignes()]) if pk else []
    retour = reverse("recueil_perso", args=[pk]) if pk else reverse("recueils")
    return render(request, "repertoire/recueil_perso_formulaire.html", {"form": form, "lignes": lignes, "objet": objet, "retour": retour})


@droit("repertoire.gerer_repertoire")
def recueil_perso_supprimer(request, pk):
    objet = get_object_or_404(RecueilPersonnalise, pk=pk)
    return supprimer(request, objet, "recueils")


@droit("repertoire.gerer_repertoire")
def recueil_perso_chercher(request):
    q = request.GET.get("q", "").strip()[:200]
    trouves = Chant.objects.filter(archive=False).chercher(q).prefetch_related("reference_set__recueil")[:8] if q else []
    trouves = avec_extraits(trouves, q)
    deja = {nombre(v) for v in request.GET.getlist("chant")}
    return render(request, "repertoire/_recueil_perso_chercher.html", {"q": q, "chants": trouves, "deja": deja})


@droit("repertoire.gerer_repertoire")
def recueil_perso_ligne(request):
    """La ligne d'un chant qu'on ajoute ; rien (204) s'il y est déjà."""
    chant = get_object_or_404(Chant, pk=nombre(request.GET.get("song")))
    if str(chant.pk) in request.GET.getlist("chant"):
        return HttpResponse(status=204)
    return render(request, "repertoire/_recueil_perso_ligne.html", {"x": ligne_perso(chant)})


@droit("repertoire.voir_partitions")
def recueil(request, pk):
    """Fiche : couverture, informations, annexes et sommaire."""
    objet = get_object_or_404(Recueil.objects.select_related("annexe_de"), pk=pk)
    retenir(request)
    annexes = objet.annexes.annotate(nombre=Count("reference"))
    return render(request, "repertoire/recueil.html", {"recueil": objet, "annexes": annexes, "lignes": objet.sommaire(), "retour": reverse("recueils")})


@droit("repertoire.gerer_repertoire")
def recueil_sommaire(request, pk):
    """Sommaire à remplir : chaque chant est choisi dans la recherche ou créé au passage."""
    objet = get_object_or_404(Recueil, pk=pk)
    retenir(request)
    nouvelle = Reference(recueil=objet)
    form = ReferenceForm(request.POST or None, instance=nouvelle)
    choisi = fiche = None
    if request.method == "POST":
        if "nouveau" in request.POST:
            fiche = ChantForm(request.POST, prefix="fiche", bref=True)
        else:
            choisi = Chant.objects.filter(pk=nombre(request.POST.get("chant"))).first()
        if choisi:
            nouvelle.chant = choisi
        if not choisi and not fiche:
            form.add_error(None, _("Cherchez le chant, puis choisissez-le dans la liste."))
        elif all([form.is_valid(), not fiche or fiche.is_valid()]):  # les erreurs des deux s'affichent ensemble
            nouvelle.chant = choisi or fiche.save()
            form.save()
            if fiche and nouvelle.nature == Reference.Nature.CELEBRATION:  # le champ, masqué, est déduit
                nouvelle.chant.temps.set(Temps.objects.filter(saison=saison_de(nouvelle.numero, form.noms)))
            messages.success(request, _("%(numero)s : %(chant)s") % {"numero": nouvelle, "chant": nouvelle.chant})
            return redirect("recueil_sommaire", pk)
    contexte = {"recueil": objet, "lignes": objet.sommaire(), "form": form, "retour": reverse("recueil", args=[pk])}
    return render(request, "repertoire/recueil_sommaire.html", contexte | {"choisi": choisi, "fiche": fiche})


@droit("repertoire.gerer_repertoire")
def recueil_editer(request, pk=None):
    objet = get_object_or_404(Recueil, pk=pk) if pk else Recueil()
    form = RecueilForm(request.POST or None, request.FILES or None, instance=objet)
    if form.is_valid():
        objet = form.save()
        return redirect("recueil", objet.pk)
    return formulaire(request, form, _("Recueil"), reverse("recueil", args=[pk]) if pk else "recueils")


@droit("repertoire.gerer_repertoire")
def recueil_pdf(request, pk):
    objet = get_object_or_404(Recueil.objects.exclude(fichier=""), pk=pk)
    form = RecueilPdfForm(request.POST or None, request.FILES or None, instance=objet)
    form.fields["fichier"].widget.attrs["required"] = True
    if form.is_valid():
        form.save()
        return redirect("recueil", pk)
    return render(request, "repertoire/recueil_pdf.html", {"form": form, "recueil": objet, "retour": reverse("recueil", args=[pk])})


@droit("repertoire.gerer_repertoire")
def recueil_supprimer(request, pk):
    """Les chants restent ; leurs références et les pages de ce recueil disparaissent."""
    objet = get_object_or_404(Recueil, pk=pk)
    return retirer_partitions(request, objet, "recueils", Partition.objects.filter(reference__recueil=pk))


@cache_control(private=True, no_cache=True)
@droit("repertoire.voir_partitions")
def recueil_fichier(request, pk):
    objet = get_object_or_404(Recueil.objects.exclude(fichier=""), pk=pk)
    if "page" in request.GET:
        return servir_feuille(request, objet.fichier, 1, objet.pages)
    return servir(objet.fichier.open, objet, "download" in request.GET, request.headers.get("Range", ""))


@cache_control(private=True, no_cache=True)
@droit("repertoire.voir_partitions")
def recueil_couverture(request, pk):
    """Image envoyée, sinon première page du PDF. Introuvable, elle laisse voir la couverture dessinée (`_couverture.html`)."""
    objet = get_object_or_404(Recueil, pk=pk)
    nom = objet.image.name or couverture(objet.fichier)
    if not nom:
        raise Http404
    marque = f'"{Path(nom).stem}"'  # une image ne change jamais : remplacée, elle change de nom
    if reponse := get_conditional_response(request, etag=marque):
        return reponse
    try:
        contenu = default_storage.open(nom)
    except FileNotFoundError:
        raise Http404
    return FileResponse(contenu, content_type="image/jpeg", headers={"ETag": marque})


@droit("repertoire.gerer_repertoire")
def reference_modifier(request, pk):
    objet = get_object_or_404(Reference.objects.select_related("recueil"), pk=pk)
    form = ReferenceForm(request.POST or None, instance=objet)
    if form.is_valid():
        form.save()
        return redirect("recueil_sommaire", objet.recueil_id)
    return formulaire(request, form, str(objet.chant), reverse("recueil_sommaire", args=[objet.recueil_id]))


@droit("repertoire.gerer_repertoire")
def reference_supprimer(request, pk):
    objet = get_object_or_404(Reference.objects.select_related("recueil"), pk=pk)
    return retirer_partitions(request, objet, reverse("recueil_sommaire", args=[objet.recueil_id]), Partition.objects.filter(reference=pk))


@droit("repertoire.gerer_repertoire")
def chants_chercher(request):
    """Chants à choisir pendant la saisie d'un sommaire."""
    q = request.GET.get("q", "").strip()[:200]
    if champ := request.GET.get("field", "")[:30]:  # `RechercheChant` : boutons radio, archivés compris
        trouves = Chant.objects.exclude(pk=nombre(request.GET.get("exclude"))).chercher(q).prefetch_related("reference_set__recueil")[:21] if q else []
        contexte = {"q": q, "champ": champ, "chants": avec_extraits(trouves[:20], q), "davantage": len(trouves) > 20}
        return render(request, "repertoire/_chant_radios.html", contexte)
    trouves = Chant.objects.filter(archive=False).chercher(q).prefetch_related("reference_set__recueil")[:8] if q else []
    trouves = avec_extraits(trouves, q)
    return render(request, "repertoire/_chercher.html", {"q": q, "chants": trouves})


@droit("repertoire.gerer_repertoire")
def chant_choisir(request):
    """Le chant retenu pour une ligne de sommaire, la fiche d'un nouveau chant (`new` : son titre), ou la recherche."""
    contexte, titre = {}, request.GET.get("new", "").replace("\0", "").strip()[:200]
    if titre:
        contexte = {"fiche": ChantForm(prefix="fiche", bref=True, initial={"titre": titre}), "doublons": Chant.objects.ressemblants(titre)[:5]}
    elif "song" in request.GET:
        contexte = {"choisi": get_object_or_404(Chant, pk=nombre(request.GET["song"]))}
    return render(request, "repertoire/_choix.html", contexte)


# Dépôt en lot

LOT = 100  # lignes vérifiées à la fois, pour rester sous la limite de champs d'un formulaire


def titre_propose(nom):
    """« 012_Ave-Maria.pdf » donne « Ave-Maria »."""
    titre = re.sub(r"[\s_]+", " ", Path(nom).stem).strip()
    return (re.sub(r"^\d+[ .–-]+", "", titre) or titre)[:200]


@droit("repertoire.gerer_repertoire")
def depots(request):
    if request.method == "POST":
        recus = 0
        for fichier in request.FILES.getlist("fichiers"):
            try:
                n = controler(fichier)
            except ValidationError as e:
                messages.error(request, e.message)
                continue
            Depot.objects.create(auteur=request.user, titre=titre_propose(fichier.name), fichier=fichier, pages=n)
            recus += 1
        if recus:
            texte = ngettext("%d fichier à vérifier.", "%d fichiers à vérifier.", recus) % recus
            messages.success(request, texte)
        return redirect("depots")
    attente = Depot.objects.filter(auteur=request.user)
    lignes = list(attente[:LOT])
    proches = {d.pk: [] for d in lignes}
    if lignes:  # une seule requête pour tout le lot
        premiers, *autres = (Chant.objects.ressemblants(d.titre).annotate(depot=Value(d.pk))[:5] for d in lignes)
        trouves = sorted(premiers.union(*autres, all=True), key=lambda c: (-c.ressemblance, c.pk))
        prefetch_related_objects(trouves, "reference_set__recueil")
        for c in trouves:
            proches[c.depot].append(c)
    for d in lignes:
        d.proches = proches[d.pk]
        surs = [c for c in d.proches if c.ressemblance > 0.85]
        d.choisi = surs[0] if len(surs) == 1 else None  # des homonymes : à la personne de choisir
    contexte = {"lignes": lignes, "reste": attente.count() - len(lignes), "retour": reverse("chants")}
    return render(request, "repertoire/depots.html", contexte)


@require_POST
@droit("repertoire.gerer_repertoire")
def depots_ranger(request):
    """Range chaque fichier dans un chant, existant ou nouveau ; `ignorer` l'abandonne."""
    nouveaux, ranges = {}, 0
    # Verrou : un double clic rangerait deux fois le même fichier.
    for d in Depot.objects.select_for_update().filter(auteur=request.user):
        if f"titre_{d.pk}" not in request.POST:
            continue  # déposé depuis l'affichage de la page
        choix = request.POST.get(f"chant_{d.pk}", "")
        if choix == "ignorer":
            d.delete()
            continue
        titre = request.POST[f"titre_{d.pk}"].strip()[:200] or d.titre
        objet = Chant.objects.filter(pk=nombre(choix)).first() or nouveaux.get(titre.casefold())
        if not objet:  # deux fichiers au même titre : deux partitions d'un seul chant
            objet = nouveaux[titre.casefold()] = Chant.objects.create(titre=titre)
        d.ranger(objet, request.POST.get(f"libelle_{d.pk}", "").strip()[:100])
        ranges += 1
    if ranges:
        messages.success(request, ngettext("%d partition ajoutée.", "%d partitions ajoutées.", ranges) % ranges)
    return redirect("depots" if Depot.objects.filter(auteur=request.user).exists() else "chants")


# Moments et temps liturgiques


@droit("repertoire.gerer_repertoire")
def classement(request):
    contexte = {
        "moments": Moment.objects.select_related("partage").prefetch_related("etiquettes"),
        "tous_temps": Temps.objects.all(),
        "etiquettes": Etiquette.objects.all(),
    }
    return render(request, "repertoire/classement.html", contexte)


def editer(request, modele, champs, titre, pk):
    objet = get_object_or_404(modele, pk=pk) if pk else None
    form = modelform_factory(modele, fields=champs)(request.POST or None, instance=objet)
    if form.is_valid():
        form.save()
        return redirect("classement")
    return formulaire(request, form, titre, "classement")


@droit("repertoire.gerer_repertoire")
def moment_editer(request, pk=None):
    objet = get_object_or_404(Moment, pk=pk) if pk else None
    form = MomentForm(request.POST or None, instance=objet)
    if form.is_valid():
        form.save()
        return redirect("classement")
    return formulaire(request, form, _("Moment"), "classement", "repertoire/moment.html")


@require_POST
@droit("repertoire.gerer_repertoire")
def moments_ranger(request):
    return ranger(request, Moment, "classement")


@require_POST
@droit("repertoire.gerer_repertoire")
def temps_ranger(request):
    return ranger(request, Temps, "classement")


@droit("repertoire.gerer_repertoire")
def moment_supprimer(request, pk):
    reponse = supprimer(request, get_object_or_404(Moment, pk=pk), "classement")
    Etiquette.objects.filter(moment=None).delete()
    return reponse


@droit("repertoire.gerer_repertoire")
def temps_editer(request, pk=None):
    return editer(request, Temps, ["nom", "saison"], _("Temps liturgique"), pk)


@droit("repertoire.gerer_repertoire")
def temps_supprimer(request, pk):
    return supprimer(request, get_object_or_404(Temps, pk=pk), "classement")


def numero(request, nom):
    return nombre(request.POST.get(nom)) or 0


def programme_du_type(pk):
    type_office = get_object_or_404(TypeOffice, pk=pk)
    return type_office, ProgrammeType.objects.get_or_create(type=type_office)[0]


def regle_form(ligne, donnees=None):
    return modelform_factory(LigneType, fields=["jours", "sauf_avent", "sauf_careme", "sauf_octave"])(donnees, instance=ligne, prefix=f"m{ligne.pk}")


@droit("repertoire.gerer_repertoire")
def programme_type(request, pk):
    """Les programmes déjà créés ne changent pas, sauf ceux, encore vides, que la personne choisit d'adapter."""
    type_office, objet = programme_du_type(pk)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "lectures":
            objet.lectures = "lectures" in request.POST
            objet.save()
        elif action == "ajouter" and (moment := Moment.objects.filter(pk=numero(request, "moment")).first()):
            LigneType.objects.get_or_create(programme=objet, moment=moment)
        elif action == "retirer":
            objet.lignetype_set.filter(pk=numero(request, "ligne")).delete()
        elif action == "regle" and (ligne := objet.lignetype_set.filter(pk=numero(request, "ligne")).first()):
            if (form := regle_form(ligne, request.POST)).is_valid():
                form.save()
        elif action == "habituelles":
            for ligne, regle in objet.regles_habituelles():
                for champ, valeur in regle.items():
                    setattr(ligne, champ, valeur)
                ligne.save()
        elif action == "adapter":
            n = adapter(type_office, request.user, request.POST.getlist("office"))
            messages.success(request, ngettext("%d programme adapté.", "%d programmes adaptés.", n) % n)
        elif action == "copier":
            source = ProgrammeType.objects.filter(pk=numero(request, "source")).exclude(pk=objet.pk).first()
            if source:
                objet.copier(source)
                messages.success(request, _("Programme type copié depuis « %s ».") % source.type)
        return redirect("type_programme", pk)
    lignes = objet.lignetype_set.select_related("moment")
    for x in lignes:
        x.form = regle_form(x)
    pris = {x.moment_id for x in lignes}
    etiquette = request.GET.get("label", "")
    groupes = []
    for e in [*Etiquette.objects.all(), None]:
        moments = [m for m in Moment.objects.filter(etiquettes=e) if m.pk not in pris] if e else [m for m in Moment.objects.filter(etiquettes=None) if m.pk not in pris]
        if moments and etiquette in ("", str(e.pk if e else "none")):
            groupes.append((e, moments))
    contexte = {
        "retour": reverse("types"),
        "type": type_office,
        "objet": objet,
        "lignes": lignes,
        "habituelles": objet.regles_habituelles(),
        "adaptables": adaptables(type_office, request.user),
        "groupes": groupes,
        "etiquettes": Etiquette.objects.all(),
        "etiquette": etiquette,
        "sources": ProgrammeType.objects.exclude(pk=objet.pk).filter(lignetype__isnull=False).distinct().select_related("type"),
    }
    return render(request, "repertoire/programme_type.html", contexte)


@require_POST
@droit("repertoire.gerer_repertoire")
def programme_type_ranger(request, pk):
    return ranger(request, programme_du_type(pk)[1].lignetype_set.all(), reverse("type_programme", args=[pk]))


# Programme d'un office : adresses doublées pour les extérieurs, voir `programme.avec_acces`


def composeur(vue):
    @avec_acces
    def controlee(request, acces):
        if not acces.compose:
            raise PermissionDenied
        return vue(request, acces)

    return controlee


def acteur(acces):
    """Les notifications ne partent jamais à l'auteur du geste ; un extérieur n'en reçoit aucune."""
    return None if acces.jeton else acces.titulaire


def preparer(lignes):
    """Ajoute à chaque ligne les partitions entre lesquelles choisir."""
    for x in lignes:
        if x.chant:
            publiees = x.chant.partition_set.filter(etat=Partition.Etat.PUBLIEE)
            x.partitions = publiees.select_related("reference__recueil").prefetch_related("fonctions")
    return lignes


@never_cache
@composeur
def programme_composer(request, acces):
    version, erreur, copie = str(acces.programme.version if acces.programme else 0), "", None
    sources = copiables(acces)
    if request.method == "POST":
        try:
            lignes = lues(request.POST)
        except ValueError:
            return HttpResponseBadRequest()
        publier = "publier" in request.POST
        if enregistrer(acces, acteur(acces), lignes, request.POST.get("version"), publier):
            if acces.pdf:  # envoyé pendant la saisie
                messages.warning(request, _("Programme enregistré, mais masqué par le PDF de cet office."))
            else:
                messages.success(request, _("Programme publié.") if publier else _("Programme enregistré."))
            return redirect(acces.retour)
        erreur = _("Quelqu'un a modifié ce programme entre-temps. Enregistrer de nouveau remplacera ses changements.")
    else:
        copie = next((p for p in sources if str(p.pk) == request.GET.get("copy")), None)
        lignes = depart(acces, copie)
    contexte = {
        "acces": acces,
        "office": acces.office,
        "programme": acces.programme,
        "version": version,
        "lignes": preparer(lignes),
        "moments": Moment.par_etiquette(),
        "sources": sources,
        "copie": copie,
        "erreur": erreur,
        "retour": acces.retour,
    }
    return render(request, "repertoire/composer.html", contexte)


@composeur
@require_GET
def programme_ligne(request, acces):
    """Une ligne du formulaire : avec le chant choisi (`select`), sans chant (`clear`), son moment changé (`change`), ou une nouvelle."""
    ligne = Ligne(moment=Moment.objects.filter(pk=nombre(request.GET.get("moment"))).first())
    if "select" in request.GET or "clear" in request.GET:
        ligne.texte = request.GET.get("text", "")[:300]
    if request.GET.get("moment") == LIBRE:
        ligne.libre, ligne.personnalise = request.GET.get("custom", "")[:100], True
    ligne.chant = Chant.objects.filter(pk=nombre(request.GET.get("select"))).first()
    if ligne.chant:
        ligne.partition = partition_commune(ligne.chant)
    if "change" in request.GET:
        try:
            ligne = next(iter(lues(request.GET)), ligne)
        except ValueError:
            return HttpResponseBadRequest()
    if request.GET.keys() & {"select", "clear", "change"} and ligne.moment and not ligne.partition:
        ligne.partagee = bool(ligne.moment.partage_id)
    contexte = {"acces": acces, "ligne": preparer([ligne])[0], "moments": Moment.par_etiquette(), "chercher": "clear" in request.GET}
    return render(request, "repertoire/_maker_ligne.html" if "maker" in request.GET else "repertoire/_ligne.html", contexte)


@composeur
@require_GET
def programme_chercher(request, acces):
    q = request.GET.get("q", "").strip()[:200]
    # Ni extrait ni recherche dans les paroles par un lien sans connexion : on y devinerait les mots.
    voit_paroles = not acces.jeton and acces.titulaire.has_perm("repertoire.voir_partitions")
    trouves = Chant.objects.filter(archive=False).chercher(q, paroles=voit_paroles).avec_usage().prefetch_related("reference_set__recueil")
    moment, tout = nombre(request.GET.get("moment")), "all" in request.GET
    trouves = trouves.proposes(moment, temps_du_jour(acces.office), jour_liturgique(acces.office), tout)
    if "maker" in request.GET:
        trouves = trouves.pour_reunion(acces.office)
    trouves = trouves[: 100 if tout else 12]
    if voit_paroles:
        trouves = avec_extraits(trouves, q)
    if "maker" in request.GET and voit_paroles:
        trouves = list(trouves)
        a_voir = Partition.objects.visibles(acces.titulaire).filter(chant__in=trouves).select_related("chant", "reference__recueil")
        # Comme `partition_commune` d'abord : publiée et pour tous ; à défaut, la première que la personne peut ouvrir.
        communes = set(a_voir.filter(etat=Partition.Etat.PUBLIEE, fonctions=None).values_list("pk", flat=True))
        premieres = {}
        for p in sorted(a_voir, key=lambda p: p.pk not in communes):
            premieres.setdefault(p.chant_id, p)
        for c in trouves:
            c.a_voir = premieres.get(c.pk)
    contexte = {"acces": acces, "q": q, "moment": moment, "tout": tout, "chants": trouves, "maker": "maker" in request.GET}
    return render(request, "repertoire/_proposer.html", contexte)


@require_POST
@composeur
def programme_publier(request, acces):
    # Nouvelle version : un brouillon resté ouvert ailleurs ne doit pas se diffuser en s'enregistrant.
    brouillon = Programme.objects.filter(office=acces.office, publie=False, office__programmepdf=None)
    if brouillon.update(publie=True, version=F("version") + 1):
        journaliser(acces.titulaire, gettext_lazy("Publication : programme"), plus_tard(acces.office.resume), module="repertoire")
        prevenir(acteur(acces), acces.office, gettext_lazy("Programme des chants publié : %s"))
        messages.success(request, _("Programme publié."))
    return redirect(acces.retour)


@require_POST
@composeur
def programme_depublier(request, acces):
    """Repasse en brouillon : l'équipe ne voit plus le programme jusqu'à la prochaine publication."""
    # Nouvelle version : une saisie ouverte pendant qu'il était publié ne doit pas s'enregistrer sans le savoir.
    publie = Programme.objects.filter(office=acces.office, publie=True, office__programmepdf=None)
    if publie.update(publie=False, version=F("version") + 1):
        niveau = Journal.Niveau.WARNING if acces.office.est_passe else Journal.Niveau.INFO
        journaliser(acces.titulaire, gettext_lazy("Retour en brouillon : programme"), plus_tard(acces.office.resume), "", niveau, "repertoire")
        if Instance.objects.get().prevenir_brouillon:
            prevenir(acteur(acces), acces.office, gettext_lazy("Programme des chants retiré, en cours de modification : %s"))
        messages.success(request, _("Programme repassé en brouillon."))
    return redirect(acces.retour)


@never_cache
@avec_acces
def programme_pdf(request, acces):
    """Toutes les partitions de la personne pour cet office, en un seul fichier ; ou le programme fait hors de l'application."""
    mode = request.GET.get("mode")
    droit = acces.visible if acces.pdf or mode in ("cover", "sheet") else acces.telechargeable  # programme seul : pas besoin de droit sur les partitions
    if not (droit and acces.exportable):
        raise Http404
    nom = f"{localdate(acces.office.debut)} {acces.office}"
    if acces.pdf:
        if "page" in request.GET:
            return servir_feuille(request, acces.pdf.fichier, 1, acces.pdf.pages)
        return servir(acces.pdf.fichier.open, nom, "download" in request.GET, request.headers.get("Range", ""))
    if mode == "sheet":
        return servir(lambda: feuille_chants(acces), f"{nom} (chants)", "download" in request.GET)
    return servir(lambda: livret(acces, {"booklet": "livret", "cover": "garde"}.get(mode, "simple")), nom, "download" in request.GET)


PERIODE_MAX = 200 * 1024 * 1024  # octets de PDF envoyés par période


def taille(fichier):
    try:
        return fichier.size
    except (OSError, ValueError):  # fichier perdu ou absent : il sera sauté à l'assemblage
        return 0


@never_cache
def programmes_periode(request):
    """Les programmes d'une période en un seul PDF : ceux que la personne peut ouvrir un à un."""
    aujourdhui = localdate()
    initial = {"du": request.GET.get("from", aujourdhui), "au": request.GET.get("to", aujourdhui + timedelta(days=27)), "mine": "mine" in request.GET}
    form = ProgrammesForm(request.user, request.POST or None, initial=initial)
    omis, cle = [], ""
    if form.is_valid():
        du, au = form.cleaned_data["du"], form.cleaned_data["au"]
        if (au - du).days > 366:  # shortcut: PDF fabriqué pendant la requête, environ 4 s pour 100 programmes ; tâche de fond si des instances en ont plus de 500 par an
            form.add_error("au", _("Un an au plus."))
        else:
            offices = Office.objects.visibles(request.user).filter(annule=False, debut__date__range=(du, au))
            offices = offices.filter(**filtre_offices(form.cleaned_data["offices"]))
            if form.cleaned_data["mine"]:
                offices = offices.filter(pk__in=Poste.objects.filter(personne=request.user).values("office"))
            offices = list(offices.select_related("type", "lieu").order_by("debut", "pk"))
            liste = []
            for o in dimanches_et_fetes(offices) if form.cleaned_data["feast"] else offices:
                a = Acces(o, request.user)
                if a.visible and a.exportable:
                    liste.append(a)
                else:
                    omis.append(o)
            cle = ",".join(str(o.pk) for o in omis)
            if sum(taille(a.pdf.fichier) for a in liste if a.pdf) > PERIODE_MAX:  # tout est assemblé en mémoire
                form.add_error(None, _("Choisissez une période plus courte."))
            elif liste and omis and request.POST.get("omis") != cle:
                pass  # prévenir d'abord ; la confirmation ne vaut que pour cette liste d'offices
            elif sortie := programmes(liste):
                return servir(lambda: sortie, f"{du} - {au}", True)
            else:
                form.add_error(None, _("Aucun programme à imprimer sur cette période."))
    contexte = {"form": form, "titre": _("Programmes d'une période en PDF"), "retour": reverse("planning" if request.user.has_perm("planning.voir_planning") else "accueil"), "bouton": _("Télécharger"), "omis": omis, "cle": cle}
    return render(request, "repertoire/programmes_periode.html", contexte)


def noter_pdf(acces, action):
    niveau = Journal.Niveau.WARNING if acces.office.est_passe else Journal.Niveau.INFO
    journaliser(acces.titulaire, action, plus_tard(acces.office.resume), "", niveau, "repertoire")


@never_cache
@composeur
def programme_fichier(request, acces):
    """Envoie un programme fait hors de l'application, ou remplace celui déjà envoyé."""
    if request.method == "POST":  # deux envois en même temps : l'un après l'autre
        get_object_or_404(Office.objects.select_for_update(), pk=acces.office.pk)
    objet = ProgrammePdf.objects.filter(office=acces.office).first() or ProgrammePdf(office=acces.office)
    form = ProgrammePdfForm(request.POST or None, request.FILES or None, instance=objet)
    if form.is_valid():
        if form.has_changed():
            form.save()
            noter_pdf(acces, gettext_lazy("Envoi : programme en PDF"))
            texte = gettext_lazy("Programme des chants modifié : %s") if acces.diffuse else gettext_lazy("Programme des chants publié : %s")
            prevenir(acteur(acces), acces.office, texte)
            messages.success(request, _("PDF du programme envoyé."))
        return redirect(acces.retour)
    return formulaire(request, form, _("Programme en PDF : %s") % acces.office.resume(), acces.retour, bouton=_("Envoyer"))


@never_cache
@composeur
def programme_retirer(request, acces):
    """Efface le PDF : le programme saisi, s'il existe, revient tel qu'il était."""
    if request.method == "POST":  # un envoi en même temps : l'un après l'autre, puis le PDF tel qu'il est devenu
        get_object_or_404(Office.objects.select_for_update(), pk=acces.office.pk)
    objet = ProgrammePdf.objects.filter(office=acces.office).first()
    if not objet:
        return redirect(acces.retour)
    if request.method == "POST":
        objet.delete()
        noter_pdf(acces, gettext_lazy("Retrait : programme en PDF"))
        if acces.programme and acces.programme.publie:
            prevenir(acteur(acces), acces.office, gettext_lazy("Programme des chants modifié : %s"))
        elif Instance.objects.get().prevenir_brouillon:
            prevenir(acteur(acces), acces.office, gettext_lazy("Programme des chants retiré, en cours de modification : %s"))
        messages.success(request, _("PDF du programme retiré."))
        return redirect(acces.retour)
    detail = _("Le fichier sera effacé.")
    if acces.programme:
        detail += " " + (_("Le programme saisi redeviendra visible.") if acces.programme.publie else _("Le programme saisi reviendra, en brouillon."))
    contexte = {"titre": _("Retirer le PDF du programme ?"), "detail": detail, "bouton": _("Retirer"), "retour": acces.retour}
    return render(request, "socle/supprimer.html", contexte)


@require_POST
@avec_acces
def programme_lectures(request, acces):
    """Enregistre les références tapées à la main. `aelf` : reprend celles d'AELF, pour toute personne connectée qui voit l'office."""
    reprise = "aelf" in request.POST and not acces.jeton and acces.office.type.office_aelf
    if reprise:
        remplir_lectures(acces)
    elif acces.compose:
        Lectures.objects.update_or_create(office=acces.office, defaults={"texte": request.POST.get("texte", "").strip()[:1500], "aelf": ""})
    else:
        raise PermissionDenied
    if "HX-Request" in request.headers:
        contexte = contexte_lectures(acces)
        if reprise:  # sans réponse d'AELF, ne pas redemander aussitôt
            contexte["a_remplir"] = False
        return render(request, "repertoire/_lectures.html", contexte)
    return redirect(acces.retour)
