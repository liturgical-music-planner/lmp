"""Actions en lot sur les listes du répertoire : mêmes droits et mêmes refus qu'à l'unité."""

from collections import Counter

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, ProtectedError
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST

from socle.lot import bilan, coches, confirmer, refuser
from socle.views import droit

from .models import Chant, ChantRecueil, Etiquette, Moment, Partition, Recueil, RecueilPersonnalise, Temps, indispensables, relayer
from .views import CHANTS_MAX, lignes_perso, nombre, usage_a_venir


def titre_suppression(objets):
    return ngettext("Supprimer %d élément coché ?", "Supprimer %d éléments cochés ?", len(objets)) % len(objets)


def confirmer_suppression(request, objets, retour, detail=""):
    return confirmer(request, titre_suppression(objets), _("Supprimer"), retour, detail)


def supprimer_chacun(objets, ignores):
    """Un par un, pour le journal ; ce qui sert encore ailleurs est gardé."""
    n = 0
    for objet in objets:
        try:
            objet.delete()
            n += 1
        except ProtectedError:
            ignores[_("encore utilisé")] += 1
    return n


@require_POST
@droit("repertoire.gerer_repertoire")
def chants_lot(request):
    chants = coches(request, Chant.objects.all())
    action = request.POST.get("action")
    if not chants:
        return refuser(request, "chants", _("Rien n'est coché."))
    ignores = Counter()
    if action == "supprimer":
        if page := confirmer_suppression(request, chants, "chants"):
            return page
        autres = set(
            Partition.objects.filter(chant__in=chants).exclude(proprietaire=None).exclude(proprietaire=request.user).values_list("chant_id", flat=True)
        )
        if autres:
            ignores[_("partition déposée par d'autres personnes (archivez plutôt)")] = len(autres)
        return bilan(request, "chants", supprimer_chacun([c for c in chants if c.pk not in autres], ignores), ignores)
    if action == "archiver":
        titre = ngettext("Archiver %d chant coché ?", "Archiver %d chants cochés ?", len(chants)) % len(chants)
        if page := confirmer(request, titre, _("Archiver"), "chants"):
            return page
    if action in ("archiver", "desarchiver"):
        for chant in chants:
            chant.archive = action == "archiver"
            chant.save(update_fields=["archive"])
        return bilan(request, "chants", len(chants))
    if action == "perso":
        recueil = RecueilPersonnalise.objects.filter(pk=nombre(request.POST.get("perso"))).first()
        if not recueil:
            return refuser(request, "chants")
        presents = set(recueil.chantrecueil_set.values_list("chant_id", flat=True))
        nouveaux = [c for c in chants if c.pk not in presents]
        if len(nouveaux) < len(chants):
            ignores[_("déjà dans le recueil")] = len(chants) - len(nouveaux)
        place = max(CHANTS_MAX - len(presents), 0)
        if len(nouveaux) > place:
            ignores[_("%d chants au plus par recueil") % CHANTS_MAX] = len(nouveaux) - place
        with transaction.atomic():
            ordre = recueil.chantrecueil_set.aggregate(m=Max("ordre"))["m"] or 0
            for ordre, x in enumerate(lignes_perso([(c, None) for c in nouveaux[:place]]), ordre + 1):
                ligne = ChantRecueil.objects.create(recueil=recueil, ordre=ordre, chant=x["chant"])
                ligne.partitions.set(x["choisies"])
            recueil.save()  # inscrit au journal
        return bilan(request, "chants", len(nouveaux[:place]), ignores)
    moment = Moment.objects.filter(pk=nombre(request.POST.get("moment"))).first()
    temps = Temps.objects.filter(pk=nombre(request.POST.get("temps"))).first()
    messe = request.POST.get("messe", "").strip()[:200]
    if action not in ("ajouter", "retirer") or not (moment or temps or messe):
        return refuser(request, "chants")
    ajout = action == "ajouter"
    remplacees = sum(1 for c in chants if messe and c.messe and c.messe != messe)
    detail = ""
    if ajout and remplacees:
        detail = ngettext("%d chant a déjà un autre ordinaire de messe, qui sera remplacé.", "%d chants ont déjà un autre ordinaire de messe, qui sera remplacé.", remplacees) % remplacees
    if not ajout or detail:
        titre = ngettext("Modifier %d chant coché ?", "Modifier %d chants cochés ?", len(chants)) % len(chants)
        if page := confirmer(request, titre, _("Appliquer"), "chants", detail):
            return page
    for chant in chants:
        for valeur, liens in ((moment, chant.moments), (temps, chant.temps)):
            if valeur:
                (liens.add if ajout else liens.remove)(valeur)
        if messe and (ajout or chant.messe.casefold() == messe.casefold()):
            chant.messe = messe if ajout else ""
            chant.save(update_fields=["messe"])
    return bilan(request, "chants", len(chants))


@require_POST
@droit("repertoire.gerer_repertoire")
def recueils_lot(request):
    recueils = coches(request, Recueil.objects.all())
    action = request.POST.get("action")
    if not recueils:
        return refuser(request, "recueils", _("Rien n'est coché."))
    ignores = Counter()
    if action == "supprimer":
        partitions = Partition.objects.filter(reference__recueil__in=recueils)
        if page := confirmer_suppression(request, recueils, "recueils", usage_a_venir(partitions)):
            return page
        n = 0
        for recueil in recueils:  # l'un après l'autre : la partition restante d'un chant devient indispensable
            siennes = Partition.objects.filter(reference__recueil=recueil.pk)
            if indispensables(siennes):
                ignores[_("seule partition d'un chant déjà chanté")] += 1
                continue
            relayer(siennes)
            n += supprimer_chacun([recueil], ignores)
        return bilan(request, "recueils", n, ignores)
    categorie = request.POST.get("categorie", "").strip()[: Recueil._meta.get_field("categorie").max_length]
    if action == "categorie" and categorie or action == "sans_categorie":
        if action == "sans_categorie":
            categorie = ""
            if page := confirmer(request, _("Retirer la catégorie des recueils cochés ?"), _("Retirer"), "recueils"):
                return page
        for recueil in recueils:
            recueil.categorie = categorie
            recueil.save(update_fields=["categorie"])
        return bilan(request, "recueils", len(recueils))
    cible = request.POST.get("annexe", "")
    principal = Recueil.objects.filter(pk=nombre(cible)).first()
    if action != "annexe" or not (principal or cible == "0"):
        return refuser(request, "recueils")
    if not principal and (page := confirmer(request, _("Détacher les recueils cochés de leur recueil principal ?"), _("Détacher"), "recueils")):
        return page
    n = 0
    for recueil in recueils:
        recueil.annexe_de = principal
        try:
            recueil.clean()
        except ValidationError:
            ignores[_("annexe impossible (une annexe n'a pas d'annexe)")] += 1
            continue
        recueil.save(update_fields=["annexe_de"])
        n += 1
    return bilan(request, "recueils", n, ignores)


@require_POST
@droit("repertoire.gerer_repertoire")
def moments_lot(request):
    moments = coches(request, Moment.objects.all())
    action = request.POST.get("action")
    if not moments:
        return refuser(request, "classement", _("Rien n'est coché."))
    ignores = Counter()
    if action == "supprimer":
        if page := confirmer_suppression(request, moments, "classement"):
            return page
        n = supprimer_chacun(moments, ignores)
    else:
        nom = request.POST.get("nouvelle", "").strip()[: Etiquette._meta.get_field("nom").max_length]
        etiquette = Etiquette.objects.filter(nom__iexact=nom).first() if nom else Etiquette.objects.filter(pk=nombre(request.POST.get("etiquette"))).first()
        if action == "ajouter" and (etiquette or nom):
            etiquette = etiquette or Etiquette.objects.create(nom=nom)
            for moment in moments:
                moment.etiquettes.add(etiquette)
        elif action == "retirer" and etiquette:
            if page := confirmer(request, _("Retirer l'étiquette « %s » des moments cochés ?") % etiquette, _("Retirer"), "classement"):
                return page
            for moment in moments:
                moment.etiquettes.remove(etiquette)
        else:
            return refuser(request, "classement")
        n = len(moments)
    Etiquette.objects.filter(moment=None).delete()  # une étiquette sans moment ne sert plus
    return bilan(request, "classement", n, ignores)


@require_POST
@droit("repertoire.gerer_repertoire")
def temps_lot(request):
    temps = coches(request, Temps.objects.all())
    if not temps or request.POST.get("action") != "supprimer":
        return refuser(request, "classement", _("Rien n'est coché."))
    if page := confirmer_suppression(request, temps, "classement"):
        return page
    ignores = Counter()
    return bilan(request, "classement", supprimer_chacun(temps, ignores), ignores)
