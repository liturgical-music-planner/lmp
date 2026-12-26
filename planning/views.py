from calendar import Calendar
from collections import Counter
from datetime import date, datetime, time, timedelta
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Prefetch, ProtectedError
from django.db.models.deletion import Collector
from django import forms
from django.forms import modelform_factory
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.timezone import localdate, localtime, make_aware, now
from django.utils.translation import activate
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from socle import debit
from socle.droits import code, journaliser
from socle.emails import mail_configure
from socle.forms import CouleurInput, Pastilles, PastilleUnique
from socle.langues import NN, langue_de, plus_tard
from socle.models import LIMITES, PALETTE, Instance, Journal, Notification, Utilisateur, trier
from socle.lot import bilan, coches, confirmer, refuser
from socle.views import depart_exterieur, droit, envoyer_lien, formulaire, ranger, retenir, retour_fiche, supprimer

from . import aelf, calendrier_aelf, lieux
from .acces import creer, trouver
from .avis import affecter_en_silence, avertir, avis_absence, avertir_responsables, avertir_valideurs
from .charge import debut_semaine, depassements, par_personne
from .complements import ACCES, complements, refus
from .forms import (
    JOUR_MAX,
    JOUR_MIN,
    AbsenceForm,
    AffectationForm,
    CompetencesForm,
    CompetencesInput,
    ConfirmationForm,
    FusionForm,
    OfficeCreationForm,
    OfficeForm,
    PeriodeAelfForm,
    PublicationForm,
    SuppressionForm,
    SuppressionPeriodeForm,
    TransfertForm,
    TypeForm,
    proposables,
)
from .ics import agenda
from .liturgie import calendrier, choix, date_dans
from .mois import detail, preparer, tableau
from .models import Absence, AvisEnAttente, Candidature, Celebration, Exterieur, Fonction, GroupeOffice, JourAelf, Lien, Office, Poste, TypeOffice, cle, doublons_email, droits_a_proposer, fonctions_tenables, motif_blocage, prepare_programmes, sans_accord


def office_visible(request, pk):
    return get_object_or_404(Office.objects.visibles(request.user).select_related("type", "lieu"), pk=pk)


def volontariat():
    return Instance.objects.get().mode_affectation == Instance.Mode.VOLONTARIAT


def jour_demande(request):
    try:
        jour = date.fromisoformat(request.GET.get("date", ""))
    except ValueError:
        return localdate()
    return jour if JOUR_MIN <= jour <= JOUR_MAX else localdate()


def suite(request, defaut, *args):
    """Page de retour demandée par le formulaire, si elle est bien de cette application."""
    url = request.POST.get("next") or request.GET.get("next") or ""
    if url_has_allowed_host_and_scheme(url, allowed_hosts=None):
        return url
    return reverse(defaut, args=args)


def page_du_jour(office):
    return f"{reverse('planning')}?date={localdate(office.debut)}"


def onglets(parametres):
    """Type ou groupe choisi, filtre des offices, et onglets : un par groupe, ou par type sans groupe."""
    types = list(TypeOffice.objects.filter(pk__in=Office.objects.values("type")).select_related("groupe"))
    par_cle = {f"type={t.pk}": t for t in types} | {f"group={t.groupe_id}": t.groupe for t in types if t.groupe}
    cle = next((f"{nom}={parametres[nom]}" for nom in ("type", "group") if parametres.get(nom)), "")
    choisi = par_cle.get(cle)
    groupe = choisi.groupe if isinstance(choisi, TypeOffice) else choisi
    du_groupe = [t for t in types if groupe and t.groupe_id == groupe.pk]
    barre = {
        f"group={t.groupe_id}" if t.groupe else f"type={t.pk}": t.groupe.nom if t.groupe else t.au_pluriel for t in types
    }
    filtre = {}
    if isinstance(choisi, TypeOffice):
        filtre = {"type": choisi}
    elif choisi:
        filtre = {"type__groupe": choisi}
    return choisi, filtre, {
        "filtre": cle if choisi else "",
        "type_choisi": choisi if isinstance(choisi, TypeOffice) else None,
        "onglets": [
            (c, nom, c == (f"group={groupe.pk}" if groupe else cle))
            for c, nom in sorted(barre.items(), key=lambda x: x[1].casefold())
        ],
        "groupe": groupe,
        "sous_onglets": [(f"type={t.pk}", t.au_pluriel, t == choisi) for t in du_groupe] if len(du_groupe) > 1 else [],
    }


def voit_vacants(utilisateur):
    return utilisateur.has_perm("planning.affecter") or (utilisateur.has_perm("planning.se_proposer") and volontariat())


def dans(office):
    jours = (localdate(office.debut) - localdate()).days
    return [_("Aujourd'hui"), _("Demain")][jours] if jours < 2 else _("Dans %d jours") % jours


def urgents(postes, delai):
    """Marque ceux dont l'office est dans le délai, et les compte."""
    for p in postes:
        p.urgent = dans(p.office) if delai and localdate(p.office.debut) <= localdate() + timedelta(days=delai) else ""
    return sum(bool(p.urgent) for p in postes)


def accueil(request):
    retenir(request)
    aujourdhui = localdate()
    jours = [aujourdhui + timedelta(days=n) for n in range(7)]
    liturgie = calendrier(jours[0], jours[-1])
    postes = Poste.objects.select_related("office__type", "office__lieu", "fonction").order_by("office__debut", "pk")
    miens = list(postes.filter(personne=request.user, office__publie=True, office__fin__date__gte=aujourdhui))
    for p in miens:
        p.jour = localdate(p.office.debut)
    a_venir = [p for p in miens if p.office.fin >= now() and not p.office.annule]
    prochain = next((p for p in a_venir if p.confirme), None)
    instance = Instance.objects.get()
    attendus = [p for p in a_venir if not p.confirme]
    urgents(attendus, instance.delai_reponses)
    contexte = {
        "aujourdhui": aujourdhui,
        "liturgie": liturgie[aujourdhui],
        "attendus": attendus,
        "semaine": [(j, liturgie[j], [p for p in miens if p.jour == j]) for j in jours],
        "prochain": prochain,
        "montrer_vacants": voit_vacants(request.user),
    }
    if not request.user.has_perm("planning.voir_planning"):  # sinon, le planning les montre
        contexte["suivants"] = [p for p in miens if p.jour > jours[-1] and (p.confirme or p.office.annule)]
    if prochain:
        equipe = prochain.office.poste_set.select_related("fonction", "personne", "exterieur")
        contexte["equipe"] = equipe.exclude(pk=prochain.pk)
    if contexte["montrer_vacants"]:
        visibles = Office.objects.visibles(request.user).filter(annule=False, debut__gte=now())
        vacants = postes.vacants().filter(office__in=visibles)
        if not request.user.has_perm("planning.affecter"):  # une personne ne voit que ce où elle peut postuler
            proposes = set(Candidature.objects.filter(personne=request.user).values_list("office", "fonction"))
            vacants = vacants.filter(pk__in=[p.pk for p in postulables(request.user, vacants) if (p.office_id, p.fonction_id) not in proposes])
        if premier := vacants.first():  # ceux du premier mois concerné, comme dans le planning du mois
            debut = localtime(premier.office.debut)
            vacants = vacants.filter(office__debut__year=debut.year, office__debut__month=debut.month)
        contexte["vacants"] = vacants = list(vacants)
        contexte["urgents"] = urgents(vacants, instance.delai_vacants)
    if request.user.has_perm("planning.publier_planning"):
        fin = aujourdhui + timedelta(days=instance.delai_brouillons)
        brouillons = Office.objects.visibles(request.user).filter(publie=False, annule=False, debut__gt=now())
        brouillons = brouillons.filter(debut__date__lte=fin).select_related("type") if instance.delai_brouillons else []
        contexte |= {"brouillons": list(brouillons), "fin_brouillons": fin}
        for o in contexte["brouillons"]:
            o.dans = dans(o)
    if request.user.has_perm("planning.affecter"):
        propositions = Candidature.objects.filter(office__publie=True, office__annule=False, office__fin__gt=now())
        contexte["propositions"] = list(
            propositions.select_related("office__type", "fonction", "personne").order_by("office__debut", "pk")
        )
    if request.user.has_perm("planning.valider_absences"):
        contexte["demandes"] = list(Absence.objects.filter(etat=Absence.Etat.DEMANDEE).select_related("personne"))
    return render(request, "planning/accueil.html", contexte)


@droit("planning.voir_planning")
def planning(request):
    retenir(request)
    jour = jour_demande(request)
    mois = request.GET.get("view") == "month"
    if mois:
        debut = jour.replace(day=1)
        suivant = (debut + timedelta(days=31)).replace(day=1)
    else:
        debut = debut_semaine(jour, request.user)
        suivant = debut + timedelta(days=7)
    jours = {debut + timedelta(days=n): [] for n in range((suivant - debut).days)}
    choisi, filtre, navigation = onglets(request.GET)
    offices = Office.objects.visibles(request.user).select_related("type", "lieu").filter(**filtre)
    offices = offices.prefetch_related(
        Prefetch("poste_set", Poste.objects.select_related("fonction", "personne", "exterieur"))
    )
    offices = list(offices.filter(debut__date__gte=debut, debut__date__lt=suivant))
    liturgie = calendrier(debut, suivant)
    for office in offices:
        j = localdate(office.debut)
        jours[j].append(office)
        if office.celebration:
            office.liturgie = choix(liturgie[j], liturgie[j + timedelta(days=1)]).get(office.celebration)
    montrer_vacants = voit_vacants(request.user)
    prepare = prepare_programmes(request.user)
    contexte = navigation | {
        "prepare": prepare,
        "selection": mois and "select" in request.GET and (prepare or any(map(request.user.has_perm, ("planning.affecter", "planning.supprimer_office")))),
        "mois": mois,
        "montrer_vacants": montrer_vacants,
                "offices": offices,
        "jour": jour,
        "jours": [(j, liturgie[j], offices) for j, offices in jours.items()],
        "aujourdhui": localdate(),
        "debut": debut,
        "fin": suivant - timedelta(days=1),
        "precedent": debut - timedelta(days=1),
        "suivant": suivant,
    }
    contexte["personnes"] = preparer(offices)
    if request.user.has_perm("planning.affecter"):
        charge = depassements([o for o in offices if not o.passe])
        contexte["avertissements"] = sum(len(regles) for _p, regles in par_personne(charge))
        for o in offices:
            for poste in o.equipe:
                poste.charge = charge.get(o.pk, {}).get(poste.titulaire)
    contexte["a_pourvoir"] = sum(o.manque for o in offices if not o.annule) if montrer_vacants else 0
    if not mois:
        contexte["fonctions"] = detail(offices)
    if mois and offices:
        colonnes, lignes = tableau(contexte["jours"], bool(choisi), contexte["aujourdhui"])
        contexte |= {"colonnes": colonnes, "lignes": lignes}
        if isinstance(choisi, TypeOffice) and len(colonnes) == 1:
            contexte |= {"fonctions": detail(offices), "colonne": colonnes[0]}
            for ligne, (_j, _l, du_jour) in zip(lignes, contexte["jours"]):
                ligne["offices"] = du_jour
    return render(request, "planning/planning.html", contexte)


@never_cache  # « Précédent » ne doit pas montrer une équipe ou des choix périmés
def office(request, pk):
    """Accessible aussi sans droit sur le planning aux personnes affectées (voir `visibles`)."""
    objet = office_visible(request, pk)
    affecte = request.user.has_perm("planning.affecter")
    candidatures = {}
    for c in Candidature.objects.filter(office=objet).select_related("personne", "exterieur"):
        candidatures.setdefault(c.fonction_id, []).append(c)
    bloquants, alertes = conflits(objet)
    if affecte:
        avec_charge(alertes, objet)
    ouvert = ouvert_aux_volontaires(request.user, objet) and request.user not in bloquants
    besoins, tenables = {}, fonctions_tenables(request.user)
    postes = list(objet.poste_set.select_related("fonction", "personne", "exterieur"))
    proposes = proposables(postes) if affecte else None
    for poste in postes:
        volontaires = candidatures.get(poste.fonction_id, [])
        besoin = besoins.setdefault(
            poste.fonction,
            {"postes": [], "volontaires": volontaires, "vacant": None}
            | {"propose": any(c.personne_id == request.user.pk for c in volontaires)}
            | {"competent": poste.fonction_id in tenables},
        )
        form = AffectationForm(poste=poste, bloquants=bloquants, alertes=alertes, equipe=proposes) if affecte else None
        besoin["postes"].append((poste, form))
        if form and not poste.titulaire:
            besoin["indisponibles"] = form.indisponibles
        besoin["choix"] = besoin.get("choix") or (form and form.titulaires) or poste.titulaire
        if not poste.titulaire:
            besoin["vacant"] = poste
    double = Instance.objects.get().double_poste
    sont_competents = request.user.competences.exists()
    miens = {fonction for fonction, b in besoins.items() for poste, _form in b["postes"] if poste.personne == request.user}
    for fonction, besoin in besoins.items():
        present = fonction in miens if double else miens
        besoin["ouvert"] = ouvert and besoin["vacant"] and not present and besoin["competent"]
        # Le droit sans la fonction (décochée à la main, par exemple) : l'expliquer plutôt que cacher le bouton en silence.
        besoin["sans_fonction"] = ouvert and besoin["vacant"] and not besoin["competent"] and not sont_competents
    possibles = celebrations_possibles(objet)
    # Un choix déjà fait reste modifiable, même si le type ne le propose plus.
    choisir = len(possibles) > 1 and (objet.type.choix_celebration or objet.celebration)
    contexte = {
        "office": objet,
        "double": double,
        "occupe": any(poste.titulaire for b in besoins.values() for poste, _form in b["postes"]),
        "besoins": besoins.items(),
        "retour": f"{request.session.get('retour') or reverse('accueil')}#o{objet.pk}",
        "liturgie": possibles.get(objet.celebration, possibles[""]),
        "choix": possibles.items() if choisir else None,
        "complements": complements(request, objet),
        "lieu_pris": lieux.decrire([objet], request.user) if request.user.has_perm("planning.modifier_office") else "",
    }
    return render(request, "planning/office.html", contexte)


def celebrations_possibles(office):
    jour = localdate(office.debut)
    demain = jour + timedelta(days=1)
    liturgie = calendrier(jour, demain)
    return choix(liturgie[jour], liturgie[demain])


@require_POST
@droit("planning.modifier_office")
def office_celebration(request, pk):
    objet = office_visible(request, pk)
    cle = request.POST.get("celebration", "")
    if cle != objet.celebration and cle in celebrations_possibles(objet):
        objet.celebration = cle
        objet.save(update_fields=["celebration"])
        avertir_concernes(request.user, [objet], gettext_lazy("Célébration modifiée : %s"))
        messages.success(request, _("Célébration enregistrée."))
    return redirect("office", pk)


@never_cache  # ni gardé par le navigateur : les textes d'AELF ne sont enregistrés nulle part
def office_lectures(request, pk):
    """Textes d'AELF, lus à la demande. Jamais par le lien d'un extérieur ni sur une page publique."""
    objet = office_visible(request, pk)
    if not objet.type.office_aelf:
        raise Http404
    contexte = aelf.page(objet, request.GET.get("day", ""), request.GET.get("mass", ""))
    compose = request.user.has_perm("repertoire.composer_programmes") or objet.poste_set.filter(personne=request.user, fonction__compose=True).exists()
    contexte |= {"office": objet, "retour": reverse("office", args=[pk]), "references": compose and aelf.references(contexte)}
    panneau = "HX-Request" in request.headers  # à côté du programme en préparation : les textes sans la page
    return render(request, "planning/_lectures_textes.html" if panneau else "planning/lectures.html", contexte | {"panneau": panneau})


def verrou():
    """Une seule modification des affectations à la fois : sinon deux gestes simultanés créeraient un conflit."""
    Instance.objects.select_for_update().get()


def conflits(office):
    """Pour chaque personne indisponible à cette heure : (empêchements qui bloquent, simples alertes)."""
    return conflits_de([office])[office.pk]


def conflits_de(offices, compte=None):
    """{office.pk: conflits(office)}, en quatre requêtes quel que soit leur nombre. `compte` : pour cette seule personne."""
    if not offices:
        return {}
    periode = Office(debut=min(o.debut for o in offices), fin=max(o.fin for o in offices))
    absences = Absence.objects.pendant(periode)
    ailleurs = Poste.objects.exclude(personne=None, exterieur=None).filter(
        office__annule=False, office__debut__lt=periode.fin, office__fin__gt=periode.debut
    )
    if compte:
        absences, ailleurs = absences.filter(personne=compte), ailleurs.filter(personne=compte)
        motif = motif_blocage(compte)
        manques = {compte: motif} if motif else {}
    else:
        manques = sans_accord()
    absences = [(a.debut, a.fin, a) for a in absences.select_related("personne")]
    ailleurs = [(p.office.debut, p.office.fin, p) for p in ailleurs.select_related("office__type", "personne", "exterieur")]
    resultat = {}
    for office in offices:
        bloquants, alertes = resultat[office.pk] = {}, {}
        for debut, fin, absence in absences:
            if debut < office.fin and fin > office.debut:
                if absence.etat == Absence.Etat.VALIDEE:
                    bloquants.setdefault(absence.personne, []).append(_("absence validée"))
                else:
                    alertes.setdefault(absence.personne, []).append(_("absence demandée"))
        for debut, fin, poste in ailleurs:
            if debut < office.fin and fin > office.debut and poste.office_id != office.pk:
                texte = _("déjà pris : %s") if poste.confirme else _("à confirmer ailleurs : %s")
                texte %= f"{poste.office} {localtime(debut):%H:%M}"
                (bloquants if poste.confirme else alertes).setdefault(poste.titulaire, []).append(texte)
        for personne, motif in manques.items():
            bloquants.setdefault(personne, []).append(motif)
    return resultat


def avec_charge(alertes, office):
    """Les alertes d'affectation, plus les règles de charge que chaque personne dépasserait à cet office."""
    for personne, textes in depassements([office], tous=True).get(office.pk, {}).items():
        alertes.setdefault(personne, []).extend(textes)
    return alertes


def empechements(offices):
    """Personnes affectées qui ne peuvent pas être présentes à ces offices, en clair."""
    textes = []
    for office in offices:
        bloquants, _alertes = conflits(office)
        titulaires = {p.titulaire for p in office.poste_set.select_related("personne", "exterieur")}
        textes += [f"{office.resume()} : {t} ({', '.join(bloquants[t])})" for t in titulaires if t in bloquants]
    return textes


def ouvert_aux_volontaires(utilisateur, office):
    return (
        utilisateur.has_perm("planning.se_proposer")
        and office.publie
        and not office.annule
        and office.fin > now()
        and volontariat()
    )


ANNULER = "attribution_annuler"  # session : dernier choix de l'écran des rôles, [poste, clé d'avant, résumé]


@require_http_methods(["GET", "POST"])
@droit("planning.affecter")
def poste_affecter(request, pk, attente=False):
    """GET : petit formulaire affiché par-dessus le planning. `attente` : personne n'est prévenu tout de suite (écran des rôles)."""
    if request.method == "POST":
        verrou()
    poste = get_object_or_404(Poste, pk=pk)
    objet = office_visible(request, poste.office_id)
    bloquants, alertes = conflits(objet)
    if request.method == "GET":
        form = AffectationForm(poste=poste, bloquants=bloquants, alertes=avec_charge(alertes, objet))
        contexte = {"poste": poste, "office": objet, "form": form, "suite": suite(request, "planning")}
        return render(request, "planning/_affecter_direct.html" if attente else "planning/_affecter.html", contexte)
    form = AffectationForm(request.POST, poste=poste, bloquants=bloquants, alertes=alertes)
    if not form.is_valid():
        messages.error(request, _("Affectation impossible : cette personne n'est pas disponible pour ce poste."))
    elif form.choisi() != poste.titulaire and attente:
        ancien = poste.titulaire
        affecter_en_silence(request.user, poste, form.choisi())
        texte = f"{poste.fonction} : {form.choisi() or _('À pourvoir')}, {objet.resume()}"
        request.session[ANNULER] = [poste.pk, cle(ancien) if ancien else "", texte]
    elif form.choisi() != poste.titulaire:
        ancien = poste.personne
        poste.affecter(form.choisi())
        avertir(request.user, [(ancien, objet)], gettext_lazy("Votre présence n'est plus prévue : %s"), importante=True)
        avertir(request.user, [(poste.personne, objet)], gettext_lazy("Votre présence est prévue : %s"))
    return redirect(suite(request, "office", poste.office_id))


@require_POST
@droit("planning.affecter")
def office_affecter(request, pk):
    """Toute l'équipe d'un coup. Seules les personnes dont la situation change sont prévenues."""
    verrou()
    objet = office_visible(request, pk)
    bloquants, alertes = conflits(objet)
    postes = list(objet.poste_set.select_related("fonction", "personne", "exterieur"))
    proposes = proposables(postes)
    formulaires = [
        AffectationForm(request.POST, poste=p, bloquants=bloquants, alertes=alertes, equipe=proposes) for p in postes
    ]
    choix_faits = {}
    for form in formulaires:
        if form.has_changed():
            if not form.is_valid():
                messages.error(request, _("%s : cette personne n'est pas disponible pour ce poste.") % form.poste.fonction)
                return redirect("office", pk)
            if form.choisi() != form.poste.titulaire:
                choix_faits[form.poste] = form.choisi()
    double = Instance.objects.get().double_poste
    places = Counter((choix_faits.get(p, p.titulaire), p.fonction if double else None) for p in postes)
    for poste, titulaire in choix_faits.items():
        if titulaire and places[titulaire, poste.fonction if double else None] > 1:
            messages.error(request, _("%s ne peut pas tenir deux postes à cet office. Rien n'a été enregistré.") % titulaire)
            return redirect("office", pk)
    avant, confirmes = fonctions_par_personne(postes), {(p.titulaire, p.fonction) for p in postes if p.confirme}
    for poste, titulaire in choix_faits.items():
        poste.affecter(titulaire)
        if titulaire and not poste.confirme and (titulaire, poste.fonction) in confirmes:  # seule la ligne a changé
            poste.confirme = True
            poste.save()
    apres = fonctions_par_personne(postes)
    avertir(request.user, [(p, objet) for p in avant.keys() - apres.keys()], gettext_lazy("Votre présence n'est plus prévue : %s"), importante=True)
    avertir(request.user, [(p, objet) for p in apres.keys() - avant.keys()], gettext_lazy("Votre présence est prévue : %s"))
    deplaces = [p for p in avant.keys() & apres.keys() if avant[p] != apres[p]]
    avertir(request.user, [(p, objet) for p in deplaces], gettext_lazy("Votre poste a changé : %s"), importante=True)
    if choix_faits:
        messages.success(request, _("Équipe enregistrée."))
    return redirect("office", pk)


def fonctions_par_personne(postes):
    resultat = {}
    for p in postes:
        if p.personne:
            resultat.setdefault(p.personne, set()).add(p.fonction)
    return resultat


@require_POST
def poste_repondre(request, pk):
    verrou()
    a_venir = Poste.objects.filter(office__publie=True, office__fin__gt=now())
    poste = get_object_or_404(a_venir, pk=pk, personne=request.user, confirme=False)
    if request.POST.get("reponse") == "oui":
        bloquants = conflits(poste.office)[0].get(request.user) if not poste.office.annule else None
        if bloquants:
            messages.error(request, _("Vous ne pouvez pas confirmer : %s.") % ", ".join(bloquants))
        else:
            poste.confirme = True
            poste.save()
    elif request.POST.get("reponse") == "non":
        poste.affecter(None)
        texte = plus_tard(lambda: _("%(personne)s ne peut pas venir (%(fonction)s)") % {"personne": request.user, "fonction": poste.fonction})
        avertir_responsables(request.user, poste.office, texte, importante=True)
        if not Office.objects.visibles(request.user).filter(pk=poste.office_id).exists():
            return redirect("accueil")
    return redirect(suite(request, "office", poste.office_id))


def peut_postuler(candidat, poste):
    return bool(postulables(candidat, [poste]))


def postulables(candidat, postes):
    """Ceux de ces postes où cette personne peut se proposer, utilisateur ou extérieur : la règle unique de l'écran et du serveur.

    Ne regarde pas les candidatures déjà faites. Le nombre de requêtes ne dépend pas de celui des postes."""
    instance, exterieur = Instance.objects.get(), isinstance(candidat, Exterieur)
    permis = instance.exterieurs_se_proposent if exterieur else candidat.has_perm("planning.se_proposer")
    if not permis or instance.mode_affectation != Instance.Mode.VOLONTARIAT or motif_blocage(candidat):
        return []
    tenables = fonctions_tenables(candidat)
    postes = [p for p in postes if p.fonction_id in tenables and p.office.publie and not p.office.annule and p.office.fin > now()]
    offices = {p.office_id: p.office for p in postes}
    bloques = set() if exterieur else {pk for pk, (bloquants, _alertes) in conflits_de(list(offices.values()), candidat).items() if bloquants}
    concernes = Poste.objects.filter(office__in=list(offices)).order_by()
    libres = set(concernes.vacants().values_list("office", "fonction"))
    miens = set(concernes.filter(**{"exterieur" if exterieur else "personne": candidat}).values_list("office", "fonction"))
    pris = {office for office, _fonction in miens}
    return [
        p for p in postes
        if p.office_id not in bloques and (p.office_id, p.fonction_id) in libres
        and ((p.office_id, p.fonction_id) not in miens if instance.double_poste else p.office_id not in pris)
    ]  # fmt: skip


@require_POST
@droit("planning.se_proposer")
def poste_proposer(request, pk):
    """Se proposer, ou se retirer, pour la fonction de ce poste."""
    poste = get_object_or_404(Poste.objects.select_related("office", "fonction"), pk=pk)
    objet = office_visible(request, poste.office_id)
    if request.POST.get("propose") != "1":
        poste.candidatures().filter(personne=request.user).delete()
        return redirect("office", objet.pk)
    if not peut_postuler(request.user, poste):
        raise Http404
    _c, nouvelle = Candidature.objects.get_or_create(office=objet, fonction=poste.fonction, personne=request.user)
    if nouvelle:
        texte = plus_tard(lambda: _("%(personne)s se propose (%(fonction)s)") % {"personne": request.user, "fonction": poste.fonction})
        avertir_responsables(request.user, objet, texte)
    return redirect("office", objet.pk)


@require_POST
@droit("planning.affecter")
def candidature_traiter(request, pk):
    """Accepter affecte le volontaire, confirmé, et le prévient ; refuser retire sa proposition, sans le prévenir."""
    verrou()
    candidature = get_object_or_404(Candidature.objects.select_related("office", "fonction", "personne", "exterieur"), pk=pk)
    objet = office_visible(request, candidature.office_id)
    if request.POST.get("reponse") == "oui":
        postes = objet.poste_set.filter(fonction=candidature.fonction)
        occupes = postes if Instance.objects.get().double_poste else objet.poste_set
        poste = postes.vacants().first()
        if candidature.exterieur:
            pris = occupes.filter(exterieur=candidature.exterieur).exists()
        else:
            pris = occupes.filter(personne=candidature.personne).exists() or candidature.personne in conflits(objet)[0]
        if not poste or pris or motif_blocage(candidature.titulaire):
            messages.error(request, _("Impossible d'accepter : plus de poste libre, ou cette personne n'est pas disponible."))
        else:
            poste.affecter(candidature.titulaire)
            if candidature.personne:
                avertir(request.user, [(candidature.personne, objet)], gettext_lazy("Votre présence est prévue : %s"))
            messages.success(request, _("Proposition acceptée."))
    else:
        candidature.delete()
        messages.success(request, _("Proposition refusée."))
    return redirect(suite(request, "office", objet.pk))


@droit("planning.creer_office")
def office_creer(request):
    form = OfficeCreationForm(request.POST or None, initial={"date": request.GET.get("date"), "type": request.GET.get("type")})
    if form.is_valid() and enregistrer_sans_conflit(request, form):
        offices = form.offices
        n = len(offices)
        niveau = Journal.Niveau.WARNING if any(o.est_passe for o in offices) else Journal.Niveau.DEBUG
        journaliser_offices(request.user, gettext_lazy("Création : office"), offices, niveau)
        messages.success(request, ngettext("%d office créé en brouillon.", "%d offices créés en brouillon.", n) % n)
        if n == 1 and Office.objects.visibles(request.user).filter(pk=offices[0].pk).exists():
            return redirect("office", offices[0].pk)  # pour choisir la célébration et affecter
        return redirect(page_du_jour(offices[0]) if request.user.has_perm("planning.voir_planning") else "accueil")
    return formulaire(request, form, _("Nouvel office"), request.session.get("retour") or "planning", "planning/formulaire_equipe.html")


@require_POST
@droit("planning.creer_office")
def office_apercu(request):
    """Résumé en clair de la série, avant de la créer : rien n'est enregistré."""
    form = OfficeCreationForm(request.POST)
    lieu_pris = lieux.decrire(form.offices, request.user) if form.is_valid() else ""
    return render(request, "planning/_repetition_resume.html", {"form": form, "lieu_pris": lieu_pris})


@droit("planning.modifier_office")
def office_modifier(request, pk):
    verrou()
    objet = office_visible(request, pk)
    form = OfficeForm(request.POST or None, instance=objet)
    if form.is_valid() and enregistrer_sans_conflit(request, form):
        if any(not nom.startswith("besoin_") and nom != "suivants" for nom in form.changed_data):
            avertir_concernes(
                request.user,
                form.offices,
                gettext_lazy("Office modifié : %s"),
                gettext_lazy("%d offices qui vous concernent ont été modifiés."),
                importante=True,
            )
        if form.retires:
            avertir(
                request.user,
                [(poste.personne, poste.office) for poste in form.retires],
                gettext_lazy("Votre présence n'est plus prévue : %s"),
                gettext_lazy("Votre présence n'est plus prévue à %d offices."),
                importante=True,
            )
            noms = ", ".join(sorted({f"{poste.titulaire} ({poste.fonction})" for poste in form.retires}))
            messages.warning(request, _("Retiré avec le poste : %s.") % noms)
        if {"date", "heure", "type"} & set(form.changed_data):
            appliquer_habitudes(request, form.offices)
        messages.success(request, _("Modifications enregistrées."))
        return redirect("office", pk)
    return formulaire(request, form, _("Modifier un office"), reverse("office", args=[pk]), "planning/formulaire_equipe.html")


def enregistrer_sans_conflit(request, form):
    """Créer ou déplacer des offices ne doit pas créer d'impossibilité : sinon rien n'est enregistré."""
    cree = not form.instance.pk
    deplace = {"date", "heure", "duree"} & set(form.changed_data)
    with transaction.atomic():
        form.save()
        # Les conflits se jugent une fois toute la série déplacée.
        textes = empechements(form.offices) if deplace and not cree else []
        textes = [_("Retirez d'abord cette personne. %s") % texte for texte in textes]
        if not textes and (cree or deplace or "lieu" in form.changed_data):
            textes = refus(request, form.offices)
        if textes:
            transaction.set_rollback(True)
        elif cree:
            appliquer_habitudes(request, form.offices)
    for texte in textes:
        form.add_error(None, texte)
    return not textes


def appliquer_habitudes(request, offices):
    """Offices créés ou déplacés, une fois les avis de ce geste partis : ceux des habitudes attendent « Prévenir » ou la publication."""
    from . import habitudes  # qui dépend de ce module, par `masse`

    _n, impossibles = habitudes.appliquer(request.user, Office.objects.filter(pk__in=[o.pk for o in offices]))
    vides = [f"{h.titulaire} ({h.fonction}), {l.office.resume()} : {l.motif}" for h, l in impossibles if not l.sans_place]
    if vides and request.user.has_perm("planning.affecter"):  # le motif peut être une absence
        messages.warning(request, _("Habitude non suivie, poste laissé vide : %s.") % " ; ".join(vides))


def concernes(offices):
    """Couples (personne, office) : personnes affectées, volontaires, et celles qui ignorent encore leur retrait."""
    postes = Poste.objects.exclude(personne=None).filter(office__in=offices)
    candidatures = Candidature.objects.filter(office__in=offices)
    couples = {(p.personne, p.office) for p in postes.select_related("personne", "office__type")}
    couples |= {(c.personne, c.office) for c in candidatures.exclude(personne=None).select_related("personne", "office__type")}
    retraits = AvisEnAttente.objects.filter(office__in=offices).exclude(fonctions=[])
    couples |= {(a.personne, a.office) for a in retraits.select_related("personne", "office__type")}
    return couples


def avertir_concernes(acteur, offices, un, plusieurs=None, lien=True, importante=False):
    avertir(acteur, concernes(offices), un, plusieurs, lien, importante)


def journaliser_offices(acteur, action, offices, niveau=Journal.Niveau.INFO):
    if offices:
        cible = offices[0].resume() if len(offices) == 1 else _("%d offices") % len(offices)
        detail = "" if len(offices) == 1 else " ; ".join(o.resume() for o in offices)
        journaliser(acteur, action, cible, detail, niveau, "planning")


def publier_offices(acteur, brouillons):
    offices = list(brouillons.select_for_update())
    journaliser_offices(acteur, gettext_lazy("Publication : office"), offices)
    Office.objects.filter(pk__in=[o.pk for o in offices]).update(publie=True)
    avertir_concernes(
        acteur, offices, _("Votre présence est prévue : %s"), _("Votre présence est prévue à %d offices publiés.")
    )
    return len(offices)


@require_POST
@droit("planning.annuler_office")
def office_annuler(request, pk):
    verrou()
    objet = office_visible(request, pk)
    annule = request.POST.get("annule") == "1"
    if annule == objet.annule:
        return redirect("office", pk)
    textes = [] if annule else [_("Retirez d'abord cette personne. %s") % texte for texte in empechements([objet])]
    if not textes:
        with transaction.atomic():
            objet.annule = annule
            objet.motif_annulation = request.POST.get("motif", "").strip()[:200] if annule else ""
            objet.save(update_fields=["annule", "motif_annulation"])
            textes = [] if annule else refus(request, [objet])
            if textes:
                transaction.set_rollback(True)
    for texte in textes:
        messages.error(request, texte)
    if not textes:
        journaliser_offices(request.user, gettext_lazy("Annulation : office") if annule else gettext_lazy("Rétablissement : office"), [objet])
        avertir_concernes(request.user, [objet], gettext_lazy("Office annulé : %s") if annule else gettext_lazy("Office rétabli : %s"), importante=True)
    return redirect("office", pk)


@require_POST
@droit("planning.publier_planning")
def office_publier(request, pk):
    objet = office_visible(request, pk)
    publier_offices(request.user, Office.objects.filter(pk=objet.pk, publie=False))
    return redirect("office", pk)


def supprimer_offices(acteur, offices):
    avertir_concernes(
        acteur,
        offices,
        gettext_lazy("Office supprimé : %s"),
        gettext_lazy("%d offices qui vous concernaient ont été supprimés."),
        lien=False,
        importante=True,
    )
    Office.objects.filter(pk__in=[o.pk for o in offices]).delete()


@droit("planning.supprimer_office")
def office_supprimer(request, pk):
    objet = office_visible(request, pk)
    if objet.est_passe:
        messages.error(request, _("Cet office est passé : il ne se supprime plus. Vous pouvez l'annuler ou le corriger."))
        return redirect("office", pk)
    form = SuppressionForm(request.POST or None, office=objet) if objet.serie else None
    if request.method == "POST" and (not form or form.is_valid()):
        offices = form.offices() if form else [objet]
        supprimer_offices(request.user, offices)
        n = len(offices)
        messages.success(request, ngettext("%d office supprimé.", "%d offices supprimés.", n) % n)
        return redirect(request.session.get("retour") or page_du_jour(objet))
    contexte = {"objet": objet, "form": form, "detail": localtime(objet.debut).strftime("%d/%m/%Y %H:%M")}
    return render(request, "socle/supprimer.html", contexte | {"retour": reverse("office", args=[pk])})


@droit("planning.affecter")
def office_vider(request, pk):
    """Retire toute l'équipe : l'office reste, ses postes redeviennent à pourvoir."""
    verrou()
    objet = office_visible(request, pk)
    if objet.est_passe:
        messages.error(request, _("Cet office est passé : corrigez l'équipe poste par poste."))
        return redirect("office", pk)
    postes = [p for p in objet.poste_set.select_related("personne", "exterieur") if p.titulaire]
    n = len(postes)
    texte = ngettext("Je confirme le retrait de %d personne", "Je confirme le retrait de %d personnes", n) % n
    form = ConfirmationForm(request.POST or None, texte=texte)
    if form.is_valid():
        personnes = {p.personne for p in postes}
        for poste in postes:
            poste.affecter(None)
        avertir(request.user, [(p, objet) for p in personnes], gettext_lazy("Votre présence n'est plus prévue : %s"), importante=True)
        messages.success(request, _("Équipe vidée."))
        return redirect("office", pk)
    contexte = {
        "titre": _("Vider l'équipe de « %s » ?") % objet,
        "bouton": _("Vider l'équipe"),
        "detail": ", ".join(str(p.titulaire) for p in postes),
        "form": form,
        "retour": reverse("office", args=[pk]),
    }
    return render(request, "socle/supprimer.html", contexte)


def selection(request, form, offices, agir, textes):
    """Aperçu d'une action sur les offices d'une période, puis l'action elle-même si rien n'a changé entre-temps.

    `offices` et `agir` reçoivent les données du formulaire ; `textes` complète la page.
    `option`, s'il renvoie un texte, est une case à cocher, proposée même sans office.
    """
    contexte = {"form": form, "offices": None, "retour": request.session.get("retour") or reverse("planning")} | textes
    if form.is_valid():
        choisis = offices(form.cleaned_data).select_related("type", "lieu").prefetch_related(
            Prefetch("poste_set", Poste.objects.select_related("fonction", "personne", "exterieur"))
        )
        contexte["offices"] = choisis = list(choisis)
        preparer(choisis)
        n = len(choisis)
        contexte["option"] = option = textes["option"]() if "option" in textes else ""
        if request.method == "POST" and (n or option):
            if request.POST.get("nombre") != str(n):
                messages.warning(request, _("La liste a changé depuis l'aperçu : vérifiez-la de nouveau."))
            elif textes.get("danger") and not request.POST.get("confirmer") or not n and not request.POST.get("programmes"):
                messages.error(request, _("Cochez la case pour confirmer."))
            else:
                agir(choisis)
                if not request.user.has_perm("planning.voir_planning"):
                    return redirect("accueil")
                return redirect(request.session.get("retour") or f"{reverse('planning')}?date={form.cleaned_data['du']}")
        if not n:
            contexte |= {"resume": textes["aucun"], "bouton": _("Publier")}
            return render(request, "planning/selection.html", contexte)
        a_venir = [o for o in choisis if not o.passe and (o.publie or not textes.get("danger"))]
        contexte["prevenus"] = prevenus = trier({p for p, _o in concernes(a_venir)} - {request.user})
        manque = sum(o.manque for o in choisis if not o.annule)
        passes = sum(o.passe for o in choisis)
        effets = [
            ("at", len(prevenus), *NN("%d personne recevra une notification", "%d personnes recevront une notification")),
            ("", passes, *NN("%d office déjà passé", "%d offices déjà passés")),
        ]
        if not textes.get("danger"):
            contexte["charge"] = par_personne(depassements(choisis))
            effets.insert(1, ("al", manque, *NN("%d poste encore à pourvoir", "%d postes encore à pourvoir")))
        contexte["effets"] = [(classe, ngettext(un, plusieurs, x) % x) for classe, x, un, plusieurs in effets if x]
        contexte["effets"] = contexte["effets"] if prevenus else [("", _("Personne ne sera prévenu")), *contexte["effets"]]
        contexte["resume"] = ngettext(*textes["resume"], n) % n
        contexte["bouton"] = ngettext(*textes["bouton"], n) % n
    return render(request, "planning/selection.html", contexte)


def periode(request):
    return request.POST if request.method == "POST" else request.GET or None


@droit("planning.supprimer_office")
def offices_supprimer(request):
    """Tous les offices d'un type sur une période."""

    def offices(d):
        visibles = Office.objects.visibles(request.user)
        return visibles.filter(type__in=d["type"], debut__date__range=(d["du"], d["au"]), fin__gt=now())  # le passé reste

    def agir(choisis):
        supprimer_offices(request.user, choisis)
        n = len(choisis)
        messages.success(request, ngettext("%d office supprimé.", "%d offices supprimés.", n) % n)

    textes = {
        "titre": _("Supprimer les offices d'un type"),
        "danger": True,
        "aucun": _("Aucun office à venir de ce type sur cette période. Ce qui est passé ne se supprime plus."),
        "confirmer": _("J'ai vérifié la liste : ces offices et leurs équipes seront supprimés définitivement."),
        "resume": NN("%d office sera supprimé", "%d offices seront supprimés"),
        "bouton": NN("Supprimer %d office", "Supprimer %d offices"),
    }
    # Tant que le type n'est pas choisi, le formulaire n'est que prérempli.
    complet = request.method == "POST" or request.GET.get("type")
    form = SuppressionPeriodeForm(periode(request) if complet else None, initial={"du": request.GET.get("from"), "au": request.GET.get("to"), "type": request.GET.getlist("type")})
    return selection(request, form, offices, agir, textes)


@droit("planning.publier_planning")
def publier(request):
    form = PublicationForm(periode(request))

    def de_la_periode(d):
        return Office.objects.visibles(request.user).filter(annule=False, debut__date__range=(d["du"], d["au"]))

    def offices(d):
        return de_la_periode(d).filter(publie=False)

    def termines():  # offices déjà publiés compris ; `finis` écarte ce que la personne n'a pas le droit de publier
        return finis(request.user, de_la_periode(form.cleaned_data))

    def agir(choisis):
        if choisis:
            n = publier_offices(request.user, Office.objects.filter(pk__in=[o.pk for o in choisis], publie=False))
            messages.success(request, ngettext("%d office publié.", "%d offices publiés.", n) % n)
        if request.POST.get("programmes"):
            annoncer(request, [o for o in termines() if publier_brouillon(o)])

    def option():
        n = len(termines())
        return ngettext("Publier aussi %d programme terminé", "Publier aussi %d programmes terminés", n) % n if n else ""

    from repertoire.vues_maker import annoncer, finis, publier_brouillon  # le planning ne dépend du répertoire que pour cette case

    textes = {
        "option": option,
        "titre": _("Publier les brouillons d'une période"),
        "aucun": _("Aucun brouillon à publier sur cette période."),
        "resume": NN("%d office sera publié", "%d offices seront publiés"),
        "bouton": NN("Publier %d office", "Publier %d offices"),
    }
    return selection(request, form, offices, agir, textes)


# Types d'office et fonctions


@droit("planning.gerer_types")
def types(request):
    tous = list(TypeOffice.objects.select_related("lieu", "groupe"))
    contexte = {
        "groupes": [
            (g, [t for t in tous if t.groupe_id == g.pk], [t for t in tous if t.groupe_id != g.pk])
            for g in GroupeOffice.objects.all()
        ],
        "sans_groupe": [t for t in tous if not t.groupe_id],
        "tous_groupes": GroupeOffice.objects.all(),
    }
    return render(request, "planning/types.html", contexte)


def ranger_types(acteur, types, groupe):
    """`update` ne passe pas par les signaux du journal : une ligne pour l'ensemble."""
    noms = ", ".join(str(t) for t in types)
    if noms:
        types.update(groupe=groupe)
        journaliser(acteur, gettext_lazy("Types d'office rangés"), groupe or gettext_lazy("Sans groupe"), noms, module="planning")


@require_POST
@droit("planning.gerer_types")
def types_ranger(request):
    """Place des types dans un groupe, ou hors de tout groupe si `groupe` est vide."""
    groupe = request.POST.get("groupe")
    if groupe and not groupe.isdecimal():
        raise Http404
    groupe = get_object_or_404(GroupeOffice, pk=groupe) if groupe else None
    ranger_types(request.user, TypeOffice.objects.filter(pk__in=[pk for pk in request.POST.getlist("types") if pk.isdecimal()]), groupe)
    return redirect("types")


@require_POST
@droit("planning.gerer_types")
def types_lot(request):
    """Types cochés : les ranger dans un groupe, ou les supprimer (mêmes refus qu'à l'unité)."""
    types = coches(request, TypeOffice.objects.all())
    action, groupe = request.POST.get("action"), request.POST.get("groupe", "")
    if not types:
        return refuser(request, "types", _("Rien n'est coché."))
    if action == "grouper":
        cible = GroupeOffice.objects.filter(pk=groupe).first() if groupe.isdecimal() else None
        if not cible and groupe != "0":
            return refuser(request, "types")
        ranger_types(request.user, TypeOffice.objects.filter(pk__in=[t.pk for t in types]), cible)
        return bilan(request, "types", len(types))
    if action != "supprimer":
        return refuser(request, "types")
    titre = ngettext("Supprimer %d type d'office ?", "Supprimer %d types d'office ?", len(types)) % len(types)
    n = sum(t.habitude_set.count() for t in types)
    detail = _("Habitudes d'affectation supprimées avec : %d.") % n if n else ""
    if page := confirmer(request, titre, _("Supprimer"), "types", detail):
        return page
    faits, ignores = 0, Counter()
    for objet in types:
        try:
            objet.delete()
            faits += 1
        except ProtectedError:
            ignores[_("encore utilisé")] += 1
    return bilan(request, "types", faits, ignores)


@droit("planning.gerer_types")
def fonctions(request):
    return render(request, "planning/fonctions.html", {"fonctions": Fonction.objects.prefetch_related("inclut")})


@droit("planning.gerer_types")
def type_editer(request, pk=None):
    objet = get_object_or_404(TypeOffice, pk=pk) if pk else None
    groupe = request.GET.get("group")  # revenu de la création d'un groupe
    form = TypeForm(request.POST or None, instance=objet, initial={"groupe": groupe} if groupe or not objet else None)
    if form.is_valid():
        form.save()
        return redirect("types")
    return formulaire(request, form, _("Type d'office"), "types", "planning/formulaire_equipe.html")


@droit("planning.gerer_types")
def type_transferer(request, pk):
    objet = get_object_or_404(TypeOffice, pk=pk)
    form = TransfertForm(request.POST or None, type_office=objet)
    if form.is_valid():
        n = form.save()
        vers = form.cleaned_data["vers"]
        messages.success(
            request,
            ngettext("%(n)d office transféré vers « %(type)s ».", "%(n)d offices transférés vers « %(type)s ».", n)
            % {"n": n, "type": vers},
        )
        return redirect("types")
    return formulaire(request, form, _("Transférer les offices « %s »") % objet, "types")


def habitudes_perdues(objet):
    n = objet.habitude_set.count()
    return _("Habitudes d'affectation supprimées avec : %d.") % n if n else ""


@droit("planning.gerer_types")
def type_supprimer(request, pk):
    objet = get_object_or_404(TypeOffice, pk=pk)
    return supprimer(request, objet, "types", habitudes_perdues(objet))


@droit("planning.gerer_types")
def groupe_editer(request, pk=None):
    objet = get_object_or_404(GroupeOffice, pk=pk) if pk else None
    form = modelform_factory(GroupeOffice, fields=["nom"])(request.POST or None, instance=objet)
    # Venu d'un type (« type » : en création, sinon son numéro) : on y retourne. Pas d'adresse : rien à rediriger ailleurs.
    retour, type_de = "" if pk else request.GET.get("retour", ""), None
    if retour == "type":
        type_de = reverse("type_creer")
    elif retour.isdecimal():
        type_de = reverse("type_modifier", args=[retour])
    if form.is_valid():
        groupe = form.save()
        return redirect(f"{type_de}?group={groupe.pk}" if type_de else "types")
    return formulaire(request, form, _("Groupe d'offices"), type_de or "types")


@droit("planning.gerer_types")
def groupe_supprimer(request, pk):
    return supprimer(request, get_object_or_404(GroupeOffice, pk=pk), "types")


@droit("planning.gerer_types")
def fonction_editer(request, pk=None):
    objet = get_object_or_404(Fonction, pk=pk) if pk else None
    form = modelform_factory(
        Fonction, fields=["nom", "inclut", "compose"], widgets={"inclut": Pastilles}
    )(request.POST or None, instance=objet)
    if pk:
        form.fields["inclut"].queryset = Fonction.objects.exclude(pk=pk)
    if form.is_valid():
        form.save()
        return redirect("fonctions")
    return formulaire(request, form, _("Fonction"), "fonctions")


@require_POST
@droit("planning.gerer_types")
def fonctions_ranger(request):
    return ranger(request, Fonction, "fonctions")


@droit("planning.gerer_types")
def fonction_transferer(request, pk):
    verrou()
    objet = get_object_or_404(Fonction, pk=pk)
    form = FusionForm(request.POST or None, fonction=objet)
    if form.is_valid():
        nom = str(objet)
        form.save()
        messages.success(
            request, _("« %(de)s » transférée vers « %(vers)s ».") % {"de": nom, "vers": form.cleaned_data["vers"]}
        )
        return redirect("fonctions")
    return formulaire(request, form, _("Transférer la fonction « %s »") % objet, "fonctions")


@droit("planning.gerer_types")
def fonction_supprimer(request, pk):
    objet = get_object_or_404(Fonction, pk=pk)
    return supprimer(request, objet, "fonctions", habitudes_perdues(objet))


# Extérieurs et fonctions


@droit("planning.gerer_exterieurs")
def exterieurs(request):
    for adresse, noms in doublons_email(comptes=request.user.has_perm("socle.voir_utilisateurs")):
        messages.warning(request, _("Même e-mail pour plusieurs personnes : %(e)s (%(n)s).") % {"e": adresse, "n": ", ".join(noms)})
    return render(request, "planning/exterieurs.html", {"exterieurs": trier(Exterieur.presents().prefetch_related("competences", "lien_set"))})


@droit("planning.gerer_exterieurs")
def exterieur_editer(request, pk=None):
    objet = get_object_or_404(Exterieur, pk=pk) if pk else None
    form = modelform_factory(
        Exterieur,
        fields=[
            "nom", "email", "telephone", "couleur", "competences",
            *(["peut_reserver_orgue"] if request.user.has_perm("orgues.gerer_orgues") else []),  # sinon, la gestion des extérieurs ouvrirait celle des orgues
            *(LIMITES if Instance.objects.get().charge_exceptions else ()),
            *(["mineur", "majeur_le"] if Instance.objects.get().mineurs_nominatifs or objet and objet.mineur else []),
        ],
        widgets={"majeur_le": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"), "competences": CompetencesInput, "couleur": CouleurInput([(c, c) for c in PALETTE])},
        help_texts={"couleur": _("Affichée en beaucoup plus pâle, pour distinguer les extérieurs.")},
    )(request.POST or None, instance=objet, initial=None if objet else {"couleur": Exterieur.prochaine_couleur()})
    if form.is_valid():
        form.save()
        return redirect("exterieurs")
    return formulaire(request, form, _("Extérieur"), "exterieurs")


@droit("planning.gerer_exterieurs")
def exterieur_supprimer(request, pk):
    """Fiche jamais utilisée : effacée. Sinon anonymisée, avec le droit et la confirmation propres à cette action."""
    objet = get_object_or_404(Exterieur, pk=pk)
    try:
        Collector(objet._state.db).collect([objet])  # ce que la suppression emporterait, sans rien supprimer
    except ProtectedError:
        if not request.user.has_perm("socle.effacer_donnees_personne"):
            raise PermissionDenied(_("« %s » a déjà servi (office ou réservation d'orgue) : effacer ses données demande un droit que vous n'avez pas.") % objet)
        return depart_exterieur(request, pk)
    if "liberer" in request.POST:  # « Libérer » envoyé deux fois : rien ne retient plus la fiche, mais l'effacer se confirme à part
        return redirect(request.path)
    if request.method == "POST":
        objet.nom = _("Extérieur n° %d") % objet.pk  # la fiche est effacée : le journal n'en garde pas le nom
    detail = _("Cette fiche n'a jamais servi : elle sera effacée définitivement, avec ses liens d'accès, ses propositions et son autorisation parentale s'il y en a.")
    return supprimer(request, objet, "exterieurs", detail)


@droit("planning.gerer_competences")
def competences(request, pk):
    personne = get_object_or_404(Utilisateur, pk=pk)
    form = CompetencesForm(request.POST or None, initial={"competences": personne.competences.all()})
    if form.is_valid():
        avant, apres = set(personne.competences.all()), set(form.cleaned_data["competences"])
        # Recalculé à chaque envoi : la confirmation ne repose que sur le choix « oui » du formulaire.
        octroyer, retirer = droits_a_proposer(personne, avant, apres, request.user)
        if personne == request.user:
            retirer = []  # pas de retrait de ses propres droits : risque de verrouillage
        choix = request.POST.get("droits")
        if (octroyer or retirer) and choix not in ("oui", "non"):
            return render(request, "planning/competences_droits.html", {
                "form": form, "titre": _("Fonctions de %s") % personne, "retour": retour_fiche(request, pk),
                "octroyer": octroyer, "retirer": retirer, "personne": personne,
            })
        with transaction.atomic():
            personne.competences.set(apres)
            personne.competences_par_modeles.set(personne.competences_par_modeles.filter(pk__in=personne.competences.all()))  # décochée à la main : plus suivie par les modèles
            if choix == "oui":
                personne.user_permissions.add(*octroyer)
                personne.user_permissions.remove(*retirer)
                noms = ", ".join([f"+{code(p)}" for p in octroyer] + [f"-{code(p)}" for p in retirer])
                journaliser(request.user, gettext_lazy("Droits modifiés par les fonctions"), personne, noms, niveau=Journal.Niveau.WARNING)
        messages.success(request, _("Fonctions enregistrées."))
        return redirect(retour_fiche(request, pk))
    return formulaire(request, form, _("Fonctions de %s") % personne, retour_fiche(request, pk))


@droit("socle.voir_utilisateurs")
def ecrire(request):
    """Prépare un message dans la messagerie de la personne : l'application n'envoie rien elle-même."""
    form = CompetencesForm(request.GET if "roles" in request.GET else None)
    contexte = {"form": form, "titre": _("Écrire à…"), "retour": reverse("utilisateurs")}
    if form.is_valid():
        personnes = set()
        for fonction in form.cleaned_data["competences"]:
            personnes |= set(fonction.competents(Utilisateur).filter(is_active=True))
            if request.user.has_perm("planning.gerer_exterieurs"):
                personnes |= set(fonction.competents(Exterieur).exclude(email=""))
        instance = Instance.objects.get()
        adresses = list(dict.fromkeys(p.email for p in trier(personnes)))
        champs = {instance.ecrire_champ: adresses}
        if instance.ecrire_copie:
            champs["cc"] = [*champs.get("cc", []), instance.ecrire_copie]
        en_tetes = "&".join(f"{champ}={quote(','.join(valeurs), safe='@,')}" for champ, valeurs in champs.items())
        contexte |= {"personnes": trier(personnes), "adresses": ", ".join(adresses), "mailto": f"mailto:?{en_tetes}"}
    return render(request, "planning/ecrire.html", contexte)


# Absences


def absences(request):
    """Les siennes pour chacun ; celles de tous avec le droit de les voir ou de les valider."""
    a_venir = Absence.objects.filter(fin__gt=now()).select_related("personne")
    valide = request.user.has_perm("planning.valider_absences")
    contexte = {"miennes": request.user.absence_set.order_by("-debut")}
    if valide:
        contexte["demandes"] = Absence.objects.filter(etat=Absence.Etat.DEMANDEE).select_related("personne")
    if valide or request.user.has_perm("planning.voir_absences"):
        contexte["toutes"] = a_venir.filter(etat=Absence.Etat.VALIDEE)
    return render(request, "planning/absences.html", contexte)


def absences_planning(request):
    """Un mois, une ligne par personne absente."""
    if not (request.user.has_perm("planning.voir_absences") or request.user.has_perm("planning.valider_absences")):
        raise PermissionDenied
    jour = jour_demande(request)
    debut = jour.replace(day=1)
    suivant = (debut + timedelta(days=31)).replace(day=1)
    jours = [debut + timedelta(days=n) for n in range((suivant - debut).days)]
    minuits = [make_aware(datetime.combine(j, time.min)) for j in [*jours, suivant]]
    lignes = {}
    liste = Absence.objects.exclude(etat=Absence.Etat.REFUSEE).filter(debut__lt=minuits[-1], fin__gt=minuits[0])
    # Les validées en dernier : elles l'emportent sur une demande pour le même jour.
    for absence in sorted(liste.select_related("personne"), key=lambda a: a.etat == Absence.Etat.VALIDEE):
        cases = lignes.setdefault(absence.personne, [None] * len(jours))
        for i, (matin, soir) in enumerate(zip(minuits, minuits[1:])):
            if absence.debut < soir and absence.fin > matin:
                cases[i] = {"absence": absence, "partielle": absence.debut > matin or absence.fin < soir}
    contexte = {
        "titre": date_format(debut, "F Y").capitalize(),
        "retour": reverse("absences"),
        "jours": jours,
        "aujourdhui": localdate(),
        "precedent": debut - timedelta(days=1),
        "suivant": suivant,
        "lignes": [(p, list(zip(jours, lignes[p]))) for p in trier(lignes)],
    }
    return render(request, "planning/absences_planning.html", contexte)


def absence_creer(request):
    """Un responsable peut la saisir pour quelqu'un d'autre ; elle reste à valider, avec l'aperçu des offices touchés."""
    pour_autrui = request.user.has_perm("planning.valider_absences")
    form = AbsenceForm(request.POST or None, instance=Absence(personne=request.user), pour_autrui=pour_autrui)
    if form.is_valid():
        absence = form.save()
        texte = plus_tard(lambda: _("%(qui)s demande une absence %(quand)s.") % {"qui": absence.personne, "quand": absence})
        avertir_valideurs(request.user, texte, absence)
        messages.success(request, _("Demande enregistrée : il reste à la valider.") if pour_autrui else _("Demande envoyée."))
        return redirect("absences")
    return formulaire(request, form, _("Demander une absence"), "absences")


def absence_supprimer(request, pk):
    valide = request.user.has_perm("planning.valider_absences")
    absence = get_object_or_404(Absence if valide else request.user.absence_set, pk=pk)
    if absence.est_passe:
        messages.error(request, _("Cette absence est passée : elle ne se supprime plus."))
        return redirect("absences")
    if request.method == "POST":
        if absence.personne != request.user:
            texte = plus_tard(lambda: _("Votre absence %s a été supprimée.") % absence)
            Notification.objects.envoyer([avis_absence(absence.personne, texte, absence, importante=True)])
        elif absence.etat == Absence.Etat.VALIDEE and absence.fin > now():
            texte = plus_tard(lambda: _("%(qui)s renonce à son absence %(quand)s.") % {"qui": request.user, "quand": absence})
            avertir_valideurs(request.user, texte, absence)
        absence.delete()
        return redirect("absences")
    contexte = {"objet": absence, "detail": absence.personne, "retour": reverse("absences")}
    return render(request, "socle/supprimer.html", contexte)


@require_POST
@droit("planning.valider_absences")
def absence_traiter(request, pk):
    """Valider retire la personne des offices concernés : leurs postes redeviennent à pourvoir."""
    verrou()
    absence = get_object_or_404(Absence, pk=pk, etat=Absence.Etat.DEMANDEE)
    if request.POST.get("reponse") == "oui":
        absence.etat = Absence.Etat.VALIDEE
        postes = list(absence.postes())
        for poste in postes:
            poste.affecter(None)
        Candidature.objects.filter(
            personne=absence.personne_id, office__debut__lt=absence.fin, office__fin__gt=absence.debut
        ).delete()
        publies = len({poste.office_id for poste in postes if poste.office.publie})

        def valide():
            texte = _("Votre absence %s est validée.") % absence
            retrait = ngettext("Votre présence n'est plus prévue à %d office.", "Votre présence n'est plus prévue à %d offices.", publies)
            return f"{texte} {retrait % publies}" if publies else texte

        texte = plus_tard(valide)
    elif request.POST.get("reponse") == "non":
        absence.etat = Absence.Etat.REFUSEE
        texte = plus_tard(lambda: _("Votre absence %s est refusée.") % absence)
    else:
        return redirect("absences")
    absence.save()
    if absence.personne != request.user:
        Notification.objects.envoyer([avis_absence(absence.personne, texte, absence, importante=True)])
    return redirect("absences")


# Calendrier liturgique


@droit("planning.gerer_calendrier")
def calendrier_liturgique(request):
    """Semaine, mois ou année, selon le premier jour de semaine choisi par la personne."""
    jour = jour_demande(request)
    vue = {"week": "semaine", "year": "annee"}.get(request.GET.get("view"), "mois")
    if vue == "semaine":
        debut = debut_semaine(jour, request.user)
        fin = debut + timedelta(days=6)
    elif vue == "annee":
        debut, fin = date(jour.year, 1, 1), date(jour.year, 12, 31)
    else:
        debut = jour.replace(day=1)
        fin = (debut + timedelta(days=31)).replace(day=1) - timedelta(days=1)
    liturgie = calendrier(debut - timedelta(days=7), fin + timedelta(days=7))
    grille = Calendar(request.user.debut_semaine)
    mois = [date(debut.year, m, 1) for m in range(debut.month, fin.month + 1)] if vue != "semaine" else []
    contexte = {
        "vue": vue,
        "jour": jour,
        "debut": debut,
        "fin": fin,
        "precedent": debut - timedelta(days=1),
        "suivant": fin + timedelta(days=1),
        "aujourdhui": localdate(),
        "jours": [(debut + timedelta(days=n), liturgie[debut + timedelta(days=n)]) for n in range(7)],
        "mois": [
            (m, [[(j, liturgie[j], j.month == m.month) for j in s] for s in grille.monthdatescalendar(m.year, m.month)])
            for m in mois
        ],
        "semaine": [date(2024, 1, 1) + timedelta(days=j) for j in grille.iterweekdays()],  # un lundi : pour les noms
    }
    return render(request, "planning/calendrier.html", contexte)


@droit("planning.gerer_calendrier")
def calendrier_liste(request):
    annee = request.GET.get("year", "")
    annee = int(annee) if annee.isdecimal() and JOUR_MIN.year <= int(annee) <= JOUR_MAX.year else localdate().year
    celebrations = list(Celebration.objects.all())
    retenues = {}
    for jour, j in calendrier(date(annee, 1, 1), date(annee, 12, 31)).items():
        for c in [j.celebration, *j.facultatives]:
            if c:
                retenues[c.pk] = jour
    lignes = [(date_dans(c, annee), retenues.get(c.pk), c) for c in celebrations]
    lignes.sort(key=lambda ligne: (ligne[1] or ligne[0] or date(annee, 2, 28), ligne[2].nom))
    return render(request, "planning/calendrier_liste.html", {"annee": annee, "lignes": lignes})


@droit("planning.gerer_calendrier")
def calendrier_importer(request):
    """Calendrier liturgique : un bouton pour la base puis AELF, un aperçu, et l'application de ce qui est coché."""
    if request.method == "GET" and "HX-Request" in request.headers:  # barre de progression
        etat = calendrier_aelf.etat()
        return render(request, "planning/_calendrier_suivi.html", etat) if etat["lecture"] else HttpResponse(headers={"HX-Refresh": "true"})
    action = request.POST.get("action", "importer")
    form = PeriodeAelfForm(request.POST if action == "importer" and "debut" in request.POST else None)
    if request.method == "POST" and (not form.is_bound or form.is_valid()):
        if action == "importer":
            cles = request.POST.getlist("cle") if "choix" in request.POST else None
            n = calendrier_aelf.mettre_a_jour(cles, **(form.cleaned_data if form.is_bound else {}))
            if n:
                messages.success(request, ngettext("%d célébration ajoutée.", "%d célébrations ajoutées.", n) % n)
        elif action == "appliquer":
            attente = JourAelf.objects.filter(etat=JourAelf.Etat.ATTENTE)
            montres = [int(pk) for pk in request.POST.getlist("montre") if pk.isdecimal()]
            coches = [x for x in attente.filter(pk__in=montres) if str(x.pk) in request.POST.getlist("jour")]
            autres = attente.filter(pk__in=montres).exclude(pk__in=[x.pk for x in coches])
            calendrier_aelf.appliquer(coches)
            calendrier_aelf.ecarter(autres)
            n = len(coches)
            texte = ngettext("%d jour repris d'AELF.", "%d jours repris d'AELF.", n) % n
            if n:
                journaliser(request.user, gettext_lazy("Calendrier d'AELF appliqué"), texte, ", ".join(x.date.isoformat() for x in coches), module="planning")
            messages.success(request, texte)
        elif action == "retirer":
            JourAelf.objects.filter(etat=JourAelf.Etat.APPLIQUE).delete()
            journaliser(request.user, gettext_lazy("Calendrier d'AELF retiré"), gettext_lazy("Calendrier liturgique"), module="planning")
            messages.success(request, _("Le calendrier est de nouveau calculé par l'application."))
        elif action == "ignorer":
            bandeau = "bandeau" in request.POST
            if bandeau:  # il vaut aussi pour le calendrier de base
                calendrier_aelf.base_vue()
            calendrier_aelf.ecarter(JourAelf.objects.filter(etat=JourAelf.Etat.ATTENTE))
            return redirect("accueil" if bandeau else "calendrier_importer")
        return redirect("calendrier_importer")
    differences, gardes = calendrier_aelf.apercu()
    contexte = {"form": form, "differences": differences, "gardes": gardes, "retour": reverse("calendrier_liste"), **calendrier_aelf.etat()}
    if not contexte["manquantes"]:  # rien à importer : le bandeau n'a plus rien à dire
        calendrier_aelf.base_vue()
    contexte["repris"] = JourAelf.objects.filter(etat=JourAelf.Etat.APPLIQUE).exists()
    return render(request, "planning/calendrier_importer.html", contexte)


@droit("planning.gerer_calendrier")
def celebration_editer(request, pk=None):
    objet = get_object_or_404(Celebration, pk=pk) if pk else None
    champs = ["nom", "rang", "couleur", "regle", "jour", "mois", "decalage"]
    initial = {}
    if not objet and "date" in request.GET:  # « + » du calendrier : une fête fixe à cette date
        jour = jour_demande(request)
        initial = {"regle": Celebration.Regle.FIXE, "jour": jour.day, "mois": jour.month}
    form = modelform_factory(Celebration, fields=champs, widgets={"couleur": PastilleUnique})(request.POST or None, instance=objet, initial=initial)
    if form.is_valid():
        form.save()
        calendrier_aelf.trier()  # un jour d'AELF peut devenir gardé, ou ne plus l'être
        messages.success(request, _("Célébration enregistrée."))
        return redirect("calendrier_liste")
    return formulaire(request, form, _("Célébration"), "calendrier_liste")


@droit("planning.gerer_calendrier")
def celebration_supprimer(request, pk):
    reponse = supprimer(request, get_object_or_404(Celebration, pk=pk), "calendrier_liste")
    if request.method == "POST":
        calendrier_aelf.trier()
    return reponse


# Liens privés : extérieurs et abonnement d'agenda


def avec_liturgie(offices):
    """Ajoute à chaque office le jour liturgique célébré."""
    offices = list(offices)
    if offices:
        dates = [localdate(o.debut) for o in offices]
        liturgie = calendrier(min(dates), max(dates) + timedelta(days=1))
        for o, jour in zip(offices, dates):
            possibles = choix(liturgie[jour], liturgie[jour + timedelta(days=1)])
            o.liturgie = possibles.get(o.celebration, possibles[""])
    return offices


@require_POST
@droit("planning.gerer_exterieurs")
def exterieur_lien(request, pk):
    objet = get_object_or_404(Exterieur, pk=pk)
    jeton = request.POST.get("jeton", "")
    lien = trouver(jeton) if jeton else None
    if not lien or lien.exterieur != objet:  # sinon, on envoie par email le lien déjà affiché
        expire = now() + timedelta(days=Instance.objects.get().validite_liens)
        jeton = creer(Lien.Nature.EXTERIEUR, expire, exterieur=objet)
        journaliser(request.user, gettext_lazy("Lien d'accès généré"), objet, gettext_lazy("Extérieur"), Journal.Niveau.WARNING, module="planning")
    adresse = request.build_absolute_uri(reverse("acces", args=[jeton]))
    expire = localtime(objet.lien_set.get().expire)
    texte = _("Ce lien montre à cette personne les offices où elle est attendue, sans mot de passe, jusqu'au %s.")
    contexte = {
        "cible": objet,
        "lien": adresse,
        "jeton": jeton,
        "texte": texte % date_format(expire, "j F Y"),
        "retour": reverse("exterieurs"),
        "smtp": mail_configure() and objet.email,
    }
    if "envoyer" in request.POST and contexte["smtp"]:
        corps = plus_tard(lambda: _("Bonjour,\n\nVoici les offices où vous êtes attendu(e). Ce lien vous est personnel, valable jusqu'au %(date)s :\n%(lien)s") % {"date": date_format(expire, "j F Y"), "lien": adresse})
        envoyer_lien(request, objet.email, corps, adresse, gettext_lazy("Voir mes offices"), langue_de(objet))
    return render(request, "socle/lien.html", contexte)


@require_POST
@droit("planning.gerer_exterieurs")
def exterieur_revoquer(request, pk):
    objet = get_object_or_404(Exterieur, pk=pk)
    if objet.lien_set.all().delete()[0]:
        journaliser(request.user, gettext_lazy("Lien d'accès révoqué"), objet, gettext_lazy("Extérieur"), Journal.Niveau.WARNING, module="planning")
        messages.success(request, _("Le lien ne marche plus."))
    return redirect("exterieurs")


@login_not_required
@never_cache
def acces(request, jeton):
    """Ce que voit un extérieur : seulement ses offices publiés, en cours et à venir."""
    lien = trouver(jeton)
    if not lien or not lien.exterieur:
        return render(request, "planning/lien_invalide.html", status=404)
    offices = {}
    postes = Poste.objects.filter(exterieur=lien.exterieur, office__publie=True, office__fin__gte=now())
    for poste in postes.select_related("office__type", "office__lieu", "fonction"):
        offices.setdefault(poste.office, []).append(poste.fonction)
    equipes = {}
    equipe = Poste.objects.filter(office__in=offices).exclude(personne=None, exterieur=None).exclude(exterieur=lien.exterieur)
    for poste in equipe.select_related("fonction", "personne", "exterieur"):
        equipes.setdefault(poste.office_id, []).append(poste)
    for o, fonctions in offices.items():
        o.fonctions, o.equipe = fonctions, equipes.get(o.pk, [])
        o.complements = complements(request, o, lien.exterieur, jeton)
    liste = sorted(avec_liturgie(offices), key=lambda o: (o.debut, o.pk))
    ouverts = ouverts_exterieur(lien.exterieur)
    reponse = render(request, "planning/acces.html", {"exterieur": lien.exterieur, "offices": liste, "lien": lien, "ouverts": ouverts, "jeton": jeton} | {"ajouts": [a(request, lien.exterieur, jeton) for a in ACCES]})
    reponse["X-Robots-Tag"] = "noindex"
    return reponse


def ouverts_exterieur(exterieur):
    """Un poste par office et fonction où l'extérieur peut se proposer, avec sa candidature s'il en a déjà une."""
    proposes = {(c.office_id, c.fonction_id) for c in Candidature.objects.filter(exterieur=exterieur)}
    vus, ouverts = set(), []
    vacants = Poste.objects.vacants().filter(office__publie=True, office__annule=False, office__fin__gt=now())
    for p in postulables(exterieur, vacants.select_related("office__type", "fonction").order_by("office__debut", "pk")):
        if (p.office_id, p.fonction_id) not in vus:
            vus.add((p.office_id, p.fonction_id))
            p.propose = (p.office_id, p.fonction_id) in proposes
            ouverts.append(p)
    return ouverts


@login_not_required
@never_cache
@require_POST
def acces_proposer(request, jeton, pk):
    """Un extérieur se propose pour la fonction d'un poste vacant, ou retire sa proposition."""
    lien = trouver(jeton)
    if not lien or not lien.exterieur:
        return render(request, "planning/lien_invalide.html", status=404)
    exterieur = lien.exterieur
    if debit.trop_de_liens(request):
        return redirect("acces", jeton)
    poste = get_object_or_404(Poste.objects.select_related("office", "fonction"), pk=pk, office__publie=True)
    if request.POST.get("propose") != "1":
        poste.candidatures().filter(exterieur=exterieur).delete()
    else:
        verrou()
        if not peut_postuler(exterieur, poste):
            raise Http404
        _c, nouvelle = Candidature.objects.get_or_create(office=poste.office, fonction=poste.fonction, exterieur=exterieur)
        if nouvelle:
            texte = plus_tard(lambda: _("%(personne)s se propose (%(fonction)s)") % {"personne": exterieur, "fonction": poste.fonction})
            avertir_responsables(exterieur, poste.office, texte)
    return redirect("acces", jeton)


def abonnement(request):
    """Abonnements d'agenda de la personne connectée. Le lien n'est montré qu'à sa création."""
    natures = [Lien.Nature.PERSONNEL]
    if request.user.has_perm("planning.voir_planning"):
        natures.append(Lien.Nature.COMPLET)
    adresse = None
    nature = request.POST.get("nature")
    if request.method == "POST" and nature in natures:
        if "revoquer" in request.POST:
            request.user.lien_set.filter(nature=nature).delete()
            messages.success(request, _("Le lien ne marche plus."))
            return redirect("abonnement")
        adresse = request.build_absolute_uri(reverse("agenda", args=[creer(nature, personne=request.user)]))
    liens = {lien.nature: lien for lien in request.user.lien_set.all()}
    contexte = {
        "lignes": [(n, liens.get(n)) for n in natures],
        "nature": nature,
        "adresse": adresse,
        "retour": request.session.get("retour") or reverse("accueil"),
        "webcal": adresse and "webcal://" + adresse.split("://", 1)[1],
    }
    return render(request, "planning/abonnement.html", contexte)


@login_not_required
@never_cache
def agenda_ics(request, jeton):
    """Offices publiés, depuis trois mois. Aucun nom d'autre personne : l'agenda part chez un service externe."""
    lien = trouver(jeton)
    if not lien or not lien.personne:
        raise Http404
    activate(langue_de(lien.personne))  # le service d'agenda n'en demande aucune ; `choisir_langue` rétablit ensuite
    complet = lien.nature == Lien.Nature.COMPLET
    if complet and not lien.personne.has_perm("planning.voir_planning"):
        raise Http404
    miens = {}
    for poste in lien.personne.poste_set.select_related("fonction"):
        miens.setdefault(poste.office_id, []).append(poste)
    offices = Office.objects.filter(publie=True, fin__gte=now() - timedelta(days=90)).select_related("type", "lieu")
    if not complet:
        offices = offices.filter(pk__in=miens)
    evenements = []
    for o in avec_liturgie(offices):
        postes = miens.get(o.pk, [])
        a_confirmer = any(not poste.confirme for poste in postes)
        details = [", ".join(poste.fonction.nom for poste in postes), _("À confirmer") if a_confirmer else ""]
        description = "\n".join(filter(None, [*details, o.liturgie.nom, o.note]))
        statut = "CANCELLED" if o.annule else "TENTATIVE" if a_confirmer else "CONFIRMED"
        titre = _("Annulé : %s") % o if o.annule else str(o)  # tous les agendas n'affichent pas le statut
        url = request.build_absolute_uri(reverse("office", args=[o.pk]))
        evenements.append((o, titre, description, url, statut))
    texte = agenda(Instance.objects.get().nom, request.get_host(), evenements)
    return HttpResponse(texte, content_type="text/calendar; charset=utf-8")
