"""Pages sans compte : le signalement par la page publique d'un orgue, la demande d'un orgue, la réservation par le lien d'un extérieur.

Données venant d'inconnus : chaque requête revérifie le jeton ou le réglage, rien n'est lu dans le formulaire pour désigner
un compte (ni, pour un signalement, l'orgue), et la page ne montre jamais le nom de quelqu'un d'autre.
"""

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.timezone import now
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache

from planning.acces import trouver
from planning.models import Exterieur
from socle import debit
from socle.droits import titulaires
from socle.emails import envoyer, mail_configure
from socle.langues import plus_tard
from socle.models import Instance

from . import precisions
from .forms import DemandePubliqueForm, ReservationForm, SignalementPublicForm
from .models import Orgue, Reservation, Signalement
from .occupation import verrouiller
from .views import ajouter, demander, prevenir

PAR_HEURE = 3  # signalements publics par orgue
EN_ATTENTE = 20  # demandes publiques sans réponse, par orgue
PAR_ADRESSE = 3  # demandes publiques sans réponse, par adresse e-mail, tous orgues
A_VENIR = 30  # réservations à venir par extérieur, acceptées ou non
# Envois par heure et par adresse IP (voir `socle.debit`).
SIGNALEMENTS_IP = 15
DEMANDES_IP = 30


def sans_index(reponse):
    reponse["X-Robots-Tag"] = "noindex"
    return reponse


def invalide(request):
    return sans_index(render(request, "planning/lien_invalide.html", status=404))


def semblables(orgue, genre, resume):
    """Signalements ouverts du même problème : même genre, mêmes précisions choisies (jamais sans précision)."""
    if not resume:
        return []
    liste = Signalement.objects.filter(orgue=orgue, principal=None, genre=genre).exclude(etat=Signalement.Etat.REGLE)
    return [s for s in liste[:200] if s.precisions == resume]


def proposables(orgue):
    """Réservations que l'auteur d'un signalement peut dire être : en cours, finies depuis moins de 30 min, ou imminentes."""
    n = now()
    liste = Reservation.objects.filter(orgue=orgue, acceptee=True, annulee=False, debut__lte=n + timedelta(minutes=15), fin__gte=n - timedelta(minutes=30))
    return list(liste.select_related("personne", "exterieur"))


@login_not_required
@never_cache
def signaler_lien(request, jeton):
    if "\0" in jeton:  # refusé par la base
        return invalide(request)
    orgue = Orgue.objects.select_related("lieu").exclude(jeton_public="").filter(archive=False, jeton_public=jeton).first()
    if not orgue:
        return invalide(request)
    contexte = {"orgue": orgue, "titre": _("Signaler un problème")}
    if "thanks" in request.GET:
        return sans_index(render(request, "orgues/signaler_public.html", contexte | {"merci": True}))
    form = SignalementPublicForm(request.POST or None, instance=Signalement(orgue=orgue), propositions=proposables(orgue))
    choix = precisions.proposer(orgue, request.POST)
    if form.is_valid():
        verrouiller(pk=orgue.pk)  # deux envois simultanés ne dépassent pas la limite
        recents = Signalement.objects.filter(orgue=orgue, auteur=None, date__gte=now() - timedelta(hours=1)).count()
        if recents >= PAR_HEURE:
            form.add_error(None, _("Trop de signalements ont été envoyés pour cet orgue depuis une heure. Réessayez plus tard, ou prévenez directement la gestion des orgues."))
        else:
            if form.instance.reservation and not Reservation.objects.filter(pk=form.instance.reservation.pk).exists():
                form.instance.reservation = None  # annulée pendant la saisie
            resume = precisions.resumer(choix)
            connus = semblables(orgue, form.cleaned_data["genre"], resume)
            meme = request.POST.get("meme", "")
            if connus and not meme:  # rien n'est enregistré avant la réponse de la personne
                contexte |= {"form": form, "choix": choix, "ouvert": True, "connus": connus}
                return sans_index(render(request, "orgues/signaler_public.html", contexte))
            if debit.refuser(request, form, "signalement", SIGNALEMENTS_IP):
                contexte |= {"form": form, "choix": choix, "ouvert": bool(resume)}
                return sans_index(render(request, "orgues/signaler_public.html", contexte))
            form.instance.precisions = resume
            form.instance.principal = next((s for s in connus if str(s.pk) == meme), None)
            objet = form.save()
            texte = plus_tard(lambda: _("Un signalement arrive de la page publique : %s") % objet)
            if objet.principal:
                texte = plus_tard(lambda: _("Un signalement arrive de la page publique, rattaché à un problème connu : %s") % objet)
            prevenir(titulaires("orgues.gerer_orgues"), None, texte, "signalements", importante=True)
            return sans_index(redirect(f"{request.path}?thanks=1"))
    contexte |= {"form": form, "choix": choix, "ouvert": bool(precisions.resumer(choix))}
    return sans_index(render(request, "orgues/signaler_public.html", contexte))


@login_not_required
@never_cache
def demander_orgue(request):
    """Demande d'un groupe de passage : jamais acceptée d'office, la réponse se donne par le contact laissé."""
    instance = Instance.objects.get()
    if not instance.orgue_public:
        raise Http404
    contact = instance.orgue_contact if instance.orgue_contact_public else ""
    contexte = {"titre": _("Demander un orgue"), "contact": contact}
    if "thanks" in request.GET:
        return sans_index(render(request, "orgues/demander_public.html", contexte | {"merci": True, "accuse": mail_configure()}))
    form = DemandePubliqueForm(request.POST or None, instance=Reservation(publique=True))
    if form.is_valid() and not debit.refuser(request, form, "demande", DEMANDES_IP):
        objet = form.instance
        verrouiller(pk=objet.orgue_id)  # deux envois simultanés ne dépassent pas la limite
        # Un jour de plus : sinon, des créneaux de quelques minutes, vite passés, laisseraient envoyer des e-mails sans fin.
        attente = Reservation.objects.filter(publique=True, acceptee=False, refusee=False, fin__gte=now() - timedelta(days=1))
        if attente.filter(orgue=objet.orgue_id).count() >= EN_ATTENTE:
            form.add_error(None, _("Trop de demandes attendent déjà une réponse pour cet orgue. Réessayez plus tard, ou contactez directement le lieu."))
        elif attente.filter(email__iexact=objet.email).count() >= PAR_ADRESSE:
            form.add_error("email", _("Trois demandes attendent déjà une réponse à cette adresse. Attendez-la avant d'en envoyer une autre."))
        elif ajouter(request, objet, instance, form):
            objet.langue = get_language()
            form.save()
            # Rien de tapé par l'inconnu dans l'accusé : il ferait écrire à un tiers.
            usage = form.usages.get(form.cleaned_data["pour"], _("Autre"))
            valeurs = {"orgue": str(objet.orgue), "creneau": objet.creneau, "usage": usage}
            transaction.on_commit(lambda: envoyer("orgue_recue", objet.email, valeurs, objet.langue))
            texte = plus_tard(lambda: _("Demande d'orgue par le formulaire public : %s") % objet)  # sans le nom : il survivrait à son effacement
            prevenir(titulaires("orgues.gerer_orgues"), None, texte, "orgues_demandes", importante=True, echeance=objet.debut)
            return sans_index(redirect(f"{request.path}?thanks=1"))
    return sans_index(render(request, "orgues/demander_public.html", contexte | {"form": form}))


def exterieur_autorise(jeton):
    """L'extérieur de ce lien, s'il est valable et autorisé à réserver ; revérifié à chaque requête."""
    lien = trouver(jeton)
    return lien.exterieur if lien and lien.exterieur and lien.exterieur.peut_reserver_orgue else None


@login_not_required
@never_cache
def reserver_orgue_lien(request, jeton):
    exterieur = exterieur_autorise(jeton)
    if not exterieur:
        return invalide(request)
    retour = reverse("acces", args=[jeton])
    form = ReservationForm(request.POST or None, instance=Reservation(exterieur=exterieur), demandeur=None, gere=False)
    if form.is_valid() and not debit.refuser(request, form, "lien", debit.LIENS_MAX):
        objet, instance = form.instance, Instance.objects.get()
        verrouiller(pk=objet.orgue_id)
        objet.acceptee = instance.orgue_direct_exterieurs
        Exterieur.objects.select_for_update().get(pk=exterieur.pk)  # deux envois simultanés ne dépassent pas la limite
        if Reservation.objects.filter(exterieur=exterieur, refusee=False, fin__gte=now()).count() >= A_VENIR:
            form.add_error(None, _("Vous avez déjà %d créneaux à venir : c'est le maximum.") % A_VENIR)
        elif ajouter(request, objet, instance, form):
            form.save()
            if objet.acceptee:
                messages.success(request, _("Orgue réservé : %s") % objet)
            else:
                demander(request, objet)
            return sans_index(redirect(retour))
    contexte = {"form": form, "titre": _("Réserver un orgue"), "retour": retour, "piege": True}
    return sans_index(render(request, "socle/formulaire.html", contexte))


@login_not_required
@never_cache
def annuler_orgue_lien(request, jeton):
    exterieur = exterieur_autorise(jeton)
    if not exterieur:
        return invalide(request)
    if request.method != "POST":
        return sans_index(redirect(reverse("acces", args=[jeton])))
    if debit.trop_de_liens(request):
        return sans_index(redirect(reverse("acces", args=[jeton])))
    pk = request.POST.get("reservation", "")
    reservations = Reservation.objects.filter(exterieur=exterieur, refusee=False, fin__gt=now(), pk=pk if pk.isdecimal() and len(pk) < 19 else 0)
    objet = reservations.select_related("orgue__lieu").first()
    if objet:
        verrouiller(pk=objet.orgue_id)  # une décision de la gestion en cours la changerait
        objet = reservations.first()
    if objet:
        texte = plus_tard(lambda: _("%(personne)s annule sa réservation d'orgue : %(creneau)s") % {"personne": exterieur, "creneau": objet})
        objet.delete()
        prevenir(titulaires("orgues.gerer_orgues"), None, texte, "orgues_demandes", echeance=objet.debut)
        messages.success(request, _("Créneau annulé."))
    return sans_index(redirect(reverse("acces", args=[jeton])))
