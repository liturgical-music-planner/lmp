from datetime import date, datetime, timedelta
from functools import wraps
from itertools import groupby
from secrets import token_urlsafe

import segno
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.db.transaction import on_commit
from django.forms import TimeField, modelform_factory
from django.forms.utils import from_current_timezone
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.utils.timezone import localdate, localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from planning.models import Office, motif_blocage
from planning.views import debut_semaine, jour_demande
from socle import donnees
from socle.droits import journaliser, titulaires
from socle.emails import a_confirmer_envoi, envoyer
from socle.forms import PastilleUnique
from socle.langues import langue_commune, plus_tard
from socle.models import Instance, Lieu, Notification
from socle.templatetags.socle import lien_externe
from socle.views import droit, formulaire, ranger, retenir, supprimer

from . import inventaire, precisions
from .affiche import affiche
from .effacement import effacer_demandeur
from .forms import EffacerDemandeurForm, EntretienForm, OrgueForm, ReservationForm, SignalementForm
from .models import Entretien, Facteur, Orgue, Photo, Reservation, Signalement, Usage
from .frise import ECHELLES, dessiner, periode_frise
from .occupation import chercher_genes, decrire_genes, marges, prises, reservations_occupees, verrouiller

COMPLETES = ("orgue__lieu", "personne", "exterieur")


def gere(utilisateur):
    return utilisateur.has_perm("orgues.gerer_orgues")


def prevenir(destinataires, acteur, texte, lien, importante=False, echeance=None):
    commun = {"genre": Notification.Genre.ORGUES, "importante": importante, "echeance": echeance}
    Notification.objects.envoyer(
        Notification(destinataire=p, texte=texte, lien=reverse(lien), **commun) for p in destinataires if p and p != acteur
    )


def avec_noms(reservations, utilisateur):
    """`qui` : vide si cette personne n'a pas le droit de savoir qui a réservé."""
    voit = gere(utilisateur) or utilisateur.has_perm("orgues.voir_reservants")
    for r in reservations:
        r.mienne = r.personne_id == utilisateur.pk
        r.qui = r.titulaire if voit or r.mienne else ""
        r.ouvrable = r.mienne or gere(utilisateur)
    return reservations


def choisir(request, archives=False):
    """Menu « orgue ou lieu » des filtres. Renvoie les orgues retenus, le filtre à appliquer et de quoi afficher le menu."""
    liste = Orgue.objects.select_related("lieu")
    liste = list(liste if archives else liste.filter(archive=False))
    valeur = request.GET.get("organ", "")
    retenus = [o for o in liste if valeur in (str(o.pk), f"place-{o.lieu_id}")]
    menu = []
    for lieu, siens in groupby(liste, key=lambda o: o.lieu):
        choix = [(str(o.pk), o.nom) for o in siens]
        if len(choix) > 1:
            choix.insert(0, (f"place-{lieu.pk}", _("%s : tous ses orgues") % lieu))
        menu.append((lieu, choix))
    contexte = {"choix_orgues": menu, "valeur": valeur if retenus else ""}
    return retenus or liste, {"orgue__in": retenus} if retenus else {}, contexte


def qr(adresse):
    """QR code en SVG, fabriqué ici : l'adresse ne part chez aucun service."""
    return mark_safe(segno.make(adresse, error="m").svg_inline(border=2, light="#fff", omitsize=True))


def jour_filtre(request, nom):
    try:
        return date.fromisoformat(request.GET.get(nom, ""))
    except ValueError:
        return None


# Occupation

VISIBLES = 5  # créneaux par jour avant « Voir plus »
TYPES = [  # filtre du planning : ce qu'on y voit, cumulatif
    ("office", gettext_lazy("Offices")),
    ("interne", gettext_lazy("Réservations internes")),
    ("publique", gettext_lazy("Réservations publiques")),
    ("entretien", gettext_lazy("Entretiens")),
]
TYPES_URL = {"office": "office", "internal": "interne", "public": "publique", "maintenance": "entretien"}  # valeurs vues dans l'adresse
URL_TYPES = {interne: url for url, interne in TYPES_URL.items()}


def couper(lignes):
    """Les premiers créneaux, puis ceux à déplier. Jamais un seul : il prend autant de place que le bouton."""
    n = VISIBLES if len(lignes) > VISIBLES + 1 else len(lignes)
    return lignes[:n], lignes[n:]


def collecter(request, retenus, instance, debut, n, voir):
    """Ce qui occupe ces orgues pendant `n` jours : offices et réservations (avec leur créneau), entretiens sans créneau."""
    lignes, entretiens = [], []
    if not retenus:
        return lignes, entretiens
    avant, apres = marges(instance)
    periode = {"debut__date__gte": debut, "debut__date__lt": debut + timedelta(days=n)}
    occupants = Lieu.occupants()
    lieux = set().union(*(occupants[o.lieu_id] for o in retenus))
    offices = Office.objects.filter(annule=False, lieu__in=lieux, **periode)
    offices = offices.select_related("type", "lieu") if voir("office") else Office.objects.none()
    visibles = set(Office.objects.visibles(request.user).filter(pk__in=offices).values_list("pk", flat=True))
    for o in offices:
        ligne = {"debut": o.debut, "fin": o.fin, "prise": (o.debut - avant, o.fin + apres) if avant or apres else None}
        lignes.append(ligne | {"office": o, "visible": o.pk in visibles})
    sorte = Q(nature=Reservation.Nature.ENTRETIEN) | Q(entretien__isnull=False)
    voulues = Q(pk__in=[])
    if voir("interne"):
        voulues |= ~sorte & Q(publique=False)
    if voir("publique"):
        voulues |= ~sorte & Q(publique=True)
    if voir("entretien"):
        voulues |= sorte
    reservations = list(Reservation.objects.filter(voulues, prises(retenus, occupants), acceptee=True, **periode).select_related(*COMPLETES))
    chercher_genes(reservations, instance)
    lignes += [{"debut": r.debut, "fin": r.fin, "reservation": r} for r in avec_noms(reservations, request.user)]
    if voir("entretien"):
        dernier = debut + timedelta(days=n - 1)
        sans = Entretien.objects.filter(orgue__in=retenus, reservation__isnull=True, date__lte=dernier).select_related("orgue__lieu")
        entretiens = list(sans.filter(Q(date_fin__gte=debut) | Q(date_fin__isnull=True, date__gte=debut)))
    return lignes, entretiens


@droit("orgues.voir_orgues")
def orgues(request):
    """Occupation d'un ou plusieurs orgues (semaine, ou frise au jour, à la semaine, au mois), puis ses propres réservations à venir."""
    retenir(request)
    instance = Instance.objects.get()
    retenus, filtre, menu = choisir(request)
    choisi = retenus[0] if len(retenus) == 1 else None
    jour = jour_demande(request)
    frise = request.GET.get("view") == "timeline"
    echelle = request.GET.get("scale")
    echelle = echelle if echelle in ECHELLES else "week"
    debut, n, precedent, suivant = periode_frise(echelle if frise else "week", jour, debut_semaine(jour, request.user))
    choisis = [TYPES_URL[t] for t in request.GET.getlist("type") if t in TYPES_URL]
    voir = lambda t: not choisis or t in choisis  # noqa: E731
    lignes, entretiens = collecter(request, retenus, instance, debut, n, voir)
    jours, dessin = {}, {}
    if frise:
        dessin = dessiner(retenus, Lieu.occupants(), lignes, entretiens, echelle, debut, n, peut_reserver(request.user))
    else:
        jours = {debut + timedelta(days=i): [] for i in range(n)}
        journees = {j: [] for j in jours}  # entretiens sans créneau : toute la journée, sans bloquer l'orgue
        for x in lignes:
            jours[localdate(x["debut"])].append(x)
        for e in entretiens:
            for j in journees:
                if e.date <= j <= (e.date_fin or e.date):
                    journees[j].append({"entretien": e})
    miennes = list(Reservation.objects.filter(personne=request.user, refusee=False, fin__gte=now()).select_related(*COMPLETES))
    chercher_genes(miennes, instance)
    contexte = {
        "retenus": retenus,
        "choisi": choisi,
        "titre": choisi or (retenus[0].lieu if filtre else _("Tous les orgues")),
        "jour": jour,
        "jours": [(j, *couper(journees[j] + sorted(lignes, key=lambda x: x["debut"]))) for j, lignes in jours.items()],
        "types": [(url, dict(TYPES)[t]) for url, t in TYPES_URL.items()],
        "choisis": [URL_TYPES[t] for t in choisis],
        "adresse_types": "".join(f"&type={URL_TYPES[t]}" for t in choisis),
        "aujourdhui": localdate(),
        "debut": debut,
        "fin": debut + timedelta(days=n - 1),
        "precedent": precedent if frise else debut - timedelta(days=7),
        "suivant": suivant,
        "frise": frise,
        "echelle": echelle,
        "periode_vue": {"day": "jour", "week": "semaine", "month": "mois"}[echelle] if frise else "semaine",
        "echelles": [("day", _("Jour")), ("week", _("Semaine")), ("month", _("Mois"))],
        "miennes": miennes,
    } | menu | dessin
    return render(request, "orgues/orgues.html", contexte)


def ajouter(request, reservation, instance, form=None):
    """Accepte la réservation si le réglage le permet ; sinon dit pourquoi et renvoie False. L'orgue doit être verrouillé."""
    chercher_genes([reservation], instance)
    if reservation.offices or reservation.autres:
        texte = _("L'orgue est déjà pris : %s") % decrire_genes(reservation, request.user, instance)
        if instance.orgue_conflits != Instance.Conflits.AVERTIR:
            form.add_error(None, texte) if form else messages.error(request, texte)
            return False
        messages.warning(request, texte)
    reservation.offices, reservation.autres = [], reservations_occupees(reservation)
    if reservation.autres and request.user.is_authenticated:  # un extérieur n'a pas à connaître les réservations des autres
        messages.warning(request, _("Ce lieu en occupe un autre, où un orgue est déjà réservé : %s") % decrire_genes(reservation, request.user, instance))
    return True


def peut_reserver(utilisateur):
    return gere(utilisateur) or utilisateur.has_perm("orgues.reserver_orgue")


def demander(request, objet):
    if request.user.is_authenticated:
        messages.success(request, _("Demande envoyée : vous serez prévenu de la réponse."))
    else:  # un extérieur n'a pas de notifications : sa page montre l'état de sa demande
        messages.success(request, _("Demande envoyée : elle reste « en attente de réponse » sur cette page jusqu'à la décision."))
    texte = plus_tard(lambda: _("%(personne)s demande un orgue : %(creneau)s") % {"personne": objet.titulaire, "creneau": objet})
    prevenir(titulaires("orgues.gerer_orgues"), request.user, texte, "orgues_demandes", importante=True, echeance=objet.debut)


@droit("orgues.voir_orgues")
def reservation_creer(request):
    if not peut_reserver(request.user):
        raise PermissionDenied
    depart = {"orgue": request.GET.get("organ"), "date": request.GET.get("date"), "de": request.GET.get("from"), "a": request.GET.get("to")}
    entretien = None  # créneau bloqué pour un entretien : réservé aux gestionnaires des orgues
    if gere(request.user) and request.GET.get("maintenance", "").isdecimal():
        entretien = get_object_or_404(Entretien.objects.select_related("facteur"), pk=request.GET["maintenance"])
        depart = {"orgue": entretien.orgue_id, "date": max(entretien.date, localdate()).isoformat(), "nature": Reservation.Nature.ENTRETIEN}
    form = ReservationForm(request.POST or None, initial=depart, demandeur=request.user, gere=gere(request.user))
    retour = reverse("orgue", args=[entretien.orgue_id]) if entretien else request.session.get("retour") or reverse("orgues")
    if form.is_valid() and entretien and form.instance.orgue_id != entretien.orgue_id:
        form.add_error("orgue", _("Le créneau doit être sur l'orgue de l'entretien."))
    if form.is_valid():
        objet, instance = form.instance, Instance.objects.get()
        if entretien:
            objet.entretien, objet.personne, objet.nature = entretien, None, Reservation.Nature.ENTRETIEN
            with langue_commune():
                objet.groupe = str(entretien.facteur or _("Entretien"))
        verrouiller(pk=objet.orgue_id)
        objet.acceptee = gere(request.user) or instance.orgue_direct
        if ajouter(request, objet, instance, form):
            form.save()
            if objet.acceptee:
                messages.success(request, _("Orgue réservé : %s") % objet)
                prevenir([objet.personne], request.user, plus_tard(lambda: _("Un orgue est réservé pour vous : %s") % objet), "orgues", echeance=objet.debut)
            else:
                demander(request, objet)
            return redirect(retour)
    return formulaire(request, form, _("Réserver un orgue"), retour)


@droit("orgues.gerer_orgues")
def orgues_demandes(request):
    """Demandes en attente, puis réservations qu'un office est venu gêner."""
    retenir(request)
    _retenus, filtre, menu = choisir(request)
    du, au = jour_filtre(request, "from"), jour_filtre(request, "to")
    if du:
        filtre["debut__date__gte"] = du
    if au:
        filtre["debut__date__lte"] = au
    a_venir = Reservation.objects.filter(refusee=False, fin__gte=now(), **filtre).select_related(*COMPLETES)
    reservations, instance = list(a_venir), Instance.objects.get()
    chercher_genes(reservations, instance)
    for r in reservations:
        r.genes = decrire_genes(r, request.user, instance) if r.offices or r.autres else ""
    # Une demande à venir revenue en attente (déplacée) n'est que « à traiter ».
    traitees = Reservation.objects.filter(**filtre).filter(
        Q(acceptee=True, traitee_le__isnull=False) | Q(refusee=True) | Q(acceptee=False, fin__lt=now())
    )
    contexte = {
        "alerte_donnees": donnees.alerte(instance) if request.user.has_perm("socle.modifier_instance") else "",
        "demandes": [r for r in reservations if not r.acceptee],
        "conflits": [r for r in reservations if r.acceptee and r.offices],
        "traitees": [(titre, *dernieres(traitees.filter(publique=publique))) for titre, publique in TRAITEES],
        "du": du,
        "au": au,
        "adresse_publique": request.build_absolute_uri(reverse("demander_orgue")) if instance.orgue_public else "",
    } | menu
    return render(request, "orgues/demandes.html", contexte)


TRAITEES = [(gettext_lazy("Traitées : formulaire public"), True), (gettext_lazy("Traitées : utilisateurs et extérieurs"), False)]
PAR_BLOC = 50


def dernieres(liste):
    """Nombre total, les plus récentes par créneau, et s'il y en a plus."""
    n = liste.count()
    return n, list(liste.select_related(*COMPLETES).order_by("-debut", "-pk")[:PAR_BLOC]), n > PAR_BLOC


def rappeler_contact(request, reservation, decision, echec=False):
    """Un groupe sans compte ni lien n'apprend rien si on ne le prévient pas : la gestion le fait, avec ce qu'elle voit ici."""
    if reservation.groupe or reservation.email:
        lignes = [_("À prévenir vous-même :"), str(reservation.titulaire), reservation.email, reservation.contact, decision]
        if echec:
            lignes.append(_("L'e-mail n'est pas parti."))
        messages.warning(request, "\n".join(filter(None, lignes)), extra_tags="fenetre")


def prevenir_par_mail(request, reservation, cle, valeurs, decision):
    """Un e-mail à l'adresse laissée, si l'instance en envoie ; sinon, ou s'il échoue, la gestion prévient elle-même."""

    def agir():
        if request.POST.get("envoi") == "0" and reservation.email:  # décidé sans envoyer : la gestion prévient elle-même
            rappeler_contact(request, reservation, decision)
        elif reservation.email and envoyer(cle, reservation.email, valeurs, reservation.langue):
            messages.success(request, _("Réponse envoyée par e-mail à %s.") % reservation.email)
        else:
            rappeler_contact(request, reservation, decision, echec=bool(reservation.email))

    on_commit(agir)  # décision enregistrée et orgue déverrouillé : un serveur d'e-mails lent ne bloque personne


def valeurs_mail(r):
    """Composées à l'envoi, dans la langue du demandeur."""
    return {"orgue": str(r.orgue), "creneau": plus_tard(lambda: r.creneau), "usage": plus_tard(lambda: r.usage), "consignes": r.orgue.consignes}


def reduire(reservation, donnees):
    """Applique les heures choisies par la gestion ; renvoie False si elles sortent de la plage demandée. Sans heures, rien ne change."""
    bornes = reservation.debut, reservation.fin
    heures = []
    for nom, borne in zip(("de", "a"), bornes):
        try:
            heure = TimeField(required=False).clean(donnees.get(nom))
            heures.append(from_current_timezone(datetime.combine(localdate(borne), heure)) if heure else borne)
        except ValidationError:
            return False
    if not bornes[0] <= heures[0] < heures[1] <= bornes[1]:
        return False
    reservation.debut, reservation.fin = heures
    return True


@require_POST
@droit("orgues.gerer_orgues")
def reservation_traiter(request, pk):
    orgue = get_object_or_404(Reservation, pk=pk).orgue_id
    verrouiller(pk=orgue)
    # Relue une fois l'orgue verrouillé : quelqu'un d'autre a pu répondre entre-temps.
    objet = Reservation.objects.filter(pk=pk, acceptee=False, refusee=False).select_related(*COMPLETES).first()
    motif = request.POST.get("motif", "").strip()[:300]
    if not objet:
        messages.warning(request, _("Cette demande est déjà traitée."))
    elif objet.est_passe:
        messages.warning(request, _("Ce créneau est passé : la demande reste telle quelle."))
    elif objet.email and "envoi" not in request.POST and a_confirmer_envoi(Instance.objects.get(), "orgue_acceptee", "orgue_reduite", "orgue_refusee"):
        champs = {k: request.POST.get(k, "") for k in ("de", "a", "motif", "accepte")}
        return render(request, "orgues/traiter_envoi.html", {"titre": _("Envoyer l'e-mail de réponse ?"), "objet": objet, "champs": champs, "retour": request.session.get("retour") or reverse("orgues_demandes")})
    elif request.POST.get("accepte") == "1" and (blocage := motif_blocage(objet.personne or objet.exterieur)):
        messages.error(request, _("Impossible d'accepter : %s.") % blocage)
    elif request.POST.get("accepte") == "1":
        demande = f"{localtime(objet.debut):%H:%M} – {localtime(objet.fin):%H:%M}"
        if not reduire(objet, request.POST):
            messages.error(request, _("Horaires refusés : ils doivent rester dans ceux demandés (%s).") % demande)
        elif ajouter(request, objet, Instance.objects.get()):
            texte = plus_tard(lambda: _("Votre réservation d'orgue est acceptée : %s") % objet + (f". {objet.suivi}" if reduite else ""))
            reduite = demande != f"{localtime(objet.debut):%H:%M} – {localtime(objet.fin):%H:%M}"
            if reduite:
                with langue_commune():
                    objet.suivi = _("Horaires réduits, vous aviez demandé %s.") % demande
                    if motif:
                        objet.suivi = f"{objet.suivi} {_('Motif : %s') % motif}"[:300]
            objet.acceptee, objet.traitee_le = True, now()
            objet.save(update_fields=["acceptee", "debut", "fin", "suivi", "traitee_le"])
            prevenir([objet.personne], request.user, texte, "orgues", echeance=objet.debut)
            valeurs = valeurs_mail(objet)
            if reduite:
                decision = _("Demande acceptée avec des horaires réduits : %s") % objet.creneau
                prevenir_par_mail(request, objet, "orgue_reduite", valeurs | {"demande": demande, "motif": motif}, decision)
            else:
                prevenir_par_mail(request, objet, "orgue_acceptee", valeurs, _("Demande acceptée : %s") % objet.creneau)
    else:
        texte = plus_tard(lambda: _("Votre demande d'orgue est refusée : %s") % objet + (". " + _("Motif : %s") % motif if motif else ""))
        objet.refusee, objet.suivi, objet.traitee_le = True, motif, now()
        objet.save(update_fields=["refusee", "suivi", "traitee_le"])
        prevenir([objet.personne], request.user, texte, "orgues", importante=True, echeance=objet.debut)
        decision = _("Demande refusée") + (". " + _("Motif : %s") % motif if motif else "")
        valeurs = valeurs_mail(objet) | {"motif": motif}
        if objet.publique and objet.motif and not Usage.objects.filter(nom=objet.motif).exists():
            valeurs["usage"] = plus_tard(objet.get_nature_display)  # texte libre d'un inconnu, peut-être écrit pour un tiers
        prevenir_par_mail(request, objet, "orgue_refusee", valeurs, decision)
    return redirect(request.session.get("retour") or "orgues_demandes")


def reservation_permise(request, pk):
    """La sienne, ou n'importe laquelle pour qui gère les orgues."""
    permises = Q() if gere(request.user) else Q(personne=request.user)
    return get_object_or_404(Reservation.objects.filter(permises, refusee=False).select_related(*COMPLETES), pk=pk)


@droit("orgues.voir_orgues")
def reservation(request, pk):
    objet, instance = reservation_permise(request, pk), Instance.objects.get()
    chercher_genes([objet], instance)
    contexte = {
        "r": objet,
        "genes": decrire_genes(objet, request.user, instance) if objet.offices or objet.autres else "",
        "modifiable": peut_reserver(request.user) and objet.debut >= now(),
        "annulable": not objet.est_passe,
        "notable": gere(request.user) and objet.est_passe,
        "retour": request.session.get("retour") or reverse("orgues"),
    }
    return render(request, "orgues/reservation.html", contexte)


@droit("orgues.voir_orgues")
def reservation_modifier(request, pk):
    """Changer d'orgue ou d'heure repasse les contrôles d'une réservation neuve ; le reste se corrige librement."""
    objet = reservation_permise(request, pk)
    if not peut_reserver(request.user):
        raise PermissionDenied
    if objet.debut < now():
        raise Http404
    orgue = objet.orgue_id
    form = ReservationForm(request.POST or None, instance=objet, demandeur=request.user, gere=gere(request.user))
    if form.is_valid():
        instance = Instance.objects.get()
        verrouiller(pk__in={orgue, objet.orgue_id})
        # Relue une fois l'orgue verrouillé : elle a pu être acceptée ou annulée entre-temps.
        avant = reservation_permise(request, pk)
        objet.acceptee, objet.traitee_le, objet.suivi = avant.acceptee, avant.traitee_le, avant.suivi
        deplacee = (avant.orgue_id, avant.debut, avant.fin) != (objet.orgue_id, objet.debut, objet.fin)
        if deplacee and not gere(request.user):
            objet.acceptee = instance.orgue_direct
        if deplacee:
            objet.suivi = ""  # « Horaires réduits… » ne décrit plus ce créneau
        objet.oublier_empreinte(form.changed_data)
        if not deplacee or ajouter(request, objet, instance, form):
            form.save()
            if deplacee and not objet.acceptee and not gere(request.user):
                demander(request, objet)
            else:
                messages.success(request, _("Réservation modifiée."))
                if deplacee and gere(request.user):
                    ancien = str(avant) if avant.orgue_id != objet.orgue_id else avant.creneau
                    decision = _("Réservation déplacée : %(creneau)s (elle était : %(ancien)s)") % {"creneau": objet.creneau, "ancien": ancien}
                    if objet.acceptee:  # en attente, l'e-mail laisserait croire à un accord
                        prevenir_par_mail(request, objet, "orgue_deplacee", valeurs_mail(objet) | {"ancien": plus_tard(lambda: str(avant) if avant.orgue_id != objet.orgue_id else avant.creneau)}, decision)
                    else:
                        rappeler_contact(request, objet, decision)
            if avant.personne_id != objet.personne_id:
                prevenir([avant.personne], request.user, plus_tard(lambda: _("Votre réservation d'orgue est annulée : %s") % avant), "orgues", importante=True, echeance=avant.debut)
                prevenir([objet.personne], request.user, plus_tard(lambda: _("Un orgue est réservé pour vous : %s") % objet), "orgues", echeance=objet.debut)
            elif form.has_changed():
                prevenir([objet.personne], request.user, plus_tard(lambda: _("Votre réservation d'orgue est modifiée : %s") % objet), "orgues", importante=True, echeance=objet.debut)
            return redirect("reservation", pk)
    return formulaire(request, form, _("Modifier la réservation"), reverse("reservation", args=[pk]))


@droit("orgues.voir_orgues")
def reservation_annuler(request, pk):
    objet = reservation_permise(request, pk)
    if request.method == "POST":
        verrouiller(pk=objet.orgue_id)  # une modification en cours la recréerait
        objet = reservation_permise(request, pk)
    if request.method == "POST" and not objet.est_passe:
        prevenir([objet.personne], request.user, plus_tard(lambda: _("Votre réservation d'orgue est annulée : %s") % objet), "orgues", importante=True, echeance=objet.debut)
    pk, ouverte = objet.pk, request.method == "POST" and not objet.est_passe and gere(request.user)
    reponse = supprimer(request, objet, request.session.get("retour") or "orgues")
    if ouverte and not Reservation.objects.filter(pk=pk).exists():  # seulement une fois supprimée
        decision = _("Réservation annulée : %s") % objet.creneau
        prevenir_par_mail(request, objet, "orgue_annulee", {k: v for k, v in valeurs_mail(objet).items() if k != "consignes"}, decision)
    return reponse


@droit("orgues.gerer_orgues")
def reservation_noter(request, pk):
    """Créneau passé : dire qu'il n'a pas eu lieu, ou pourquoi. Le journal garde la trace de chaque changement."""
    objet = get_object_or_404(Reservation.objects.select_related(*COMPLETES), pk=pk, refusee=False, fin__lte=now())
    form = modelform_factory(Reservation, fields=["annulee", "suivi"])(request.POST or None, instance=objet)
    form.fields["annulee"].label_suffix = ""
    if form.is_valid():
        form.save()
        return redirect("reservation", pk)
    return formulaire(request, form, _("Noter après coup"), reverse("reservation", args=[pk]))


@droit("orgues.gerer_orgues")
def reservation_supprimer(request, pk):
    """Une demande refusée ou passée : la gestion peut l'effacer avant le délai automatique."""
    objet = get_object_or_404(Reservation.objects.filter(Q(refusee=True) | Q(fin__lte=now())), pk=pk)
    if request.method == "POST":
        objet.delete()
        return redirect("orgues_demandes")
    return render(request, "socle/supprimer.html", {"objet": objet, "retour": reverse("orgues_demandes"), "detail": _("La demande disparaît définitivement, avec les coordonnées du demandeur.")})


@droit("orgues.gerer_orgues")
def reservation_corriger(request, pk):
    """Coordonnées et textes d'une demande (refusée ou passée comprises), sans toucher au créneau."""
    objet = get_object_or_404(Reservation, pk=pk)
    # Compte, extérieur ou entretien : l'effacement automatique ne passe pas, donc pas de coordonnées, sauf celles déjà là, à retirer.
    champs = [c for c in ("groupe", "contact", "email") if objet.de_passage or getattr(objet, c)] + ["motif", "note"]
    form = modelform_factory(Reservation, fields=champs)(request.POST or None, instance=objet)
    if form.is_valid():
        objet.oublier_empreinte(form.changed_data)
        form.save()
        messages.success(request, _("Demande corrigée."))
        return redirect("orgues_demandes")
    return formulaire(request, form, _("Corriger la demande"), reverse("orgues_demandes"))


@droit("orgues.gerer_orgues")
def reservation_effacer(request, pk):
    """Effacer un demandeur sans compte ni fiche : ses données partent de toutes ses réservations, les créneaux restent."""
    objet = get_object_or_404(Reservation.de_passages(), pk=pk)
    siennes = objet.du_meme_demandeur()
    form = EffacerDemandeurForm(request.POST if request.method == "POST" else None, siennes=siennes)
    if form.is_valid():
        n = effacer_demandeur(form.cleaned_data["reservations"])
        journaliser(request.user, gettext_lazy("Données personnelles effacées : demandeur d'orgue"), objet, gettext_lazy("%d réservation(s)") % n, module="orgues")
        messages.success(request, _("Données du demandeur effacées sur %d réservation(s).") % n)
        return redirect("orgues_demandes")
    total = siennes.count()
    detail = _(
        "Nom, e-mail, téléphone, précision et notes seront effacés définitivement sur les réservations cochées, ainsi que le nom sur les signalements rattachés. "
        "%(n)d réservation(s), dont %(futures)d à venir. Les créneaux restent. Pour libérer un créneau à venir ou prévenir le demandeur, faites-le avant."
    ) % {"n": total, "futures": siennes.filter(refusee=False, fin__gt=now()).count()}
    if total > 1:
        detail += " " + _("Ces réservations ont la même adresse e-mail, mais personne ne l'a vérifiée : décochez celles d'une autre personne.")
    if not objet.email and not objet.empreinte:
        detail += " " + _("Sans e-mail, ses autres réservations ne peuvent pas être retrouvées : seule celle-ci est concernée.")
    contexte = {"titre": _("Effacer le demandeur « %s » ?") % objet.titulaire, "form": form, "detail": detail, "bouton": _("Effacer ce demandeur")}
    return render(request, "socle/supprimer.html", contexte | {"retour": reverse("orgues_demandes")})


# Fiches


@droit("orgues.voir_orgues")
def orgues_fiches(request):
    retenir(request)
    liste = Orgue.objects.select_related("lieu")
    if not gere(request.user):
        liste = liste.filter(archive=False)
    lieux = Lieu.objects.filter(pk__in=liste.values("lieu"))
    q, lieu = request.GET.get("q", "").strip()[:200], request.GET.get("place", "")
    for mot in q.split():
        liste = liste.filter(Q(nom__icontains=mot) | Q(lieu__nom__icontains=mot) | Q(facteur__icontains=mot))
    choisi = next((x for x in lieux if str(x.pk) == lieu), None)
    if choisi:
        liste = liste.filter(lieu=choisi)
    return render(request, "orgues/fiches.html", {"orgues": liste, "q": q, "lieux": lieux, "lieu": choisi})


@droit("orgues.voir_orgues")
def orgue(request, pk):
    objet = get_object_or_404(Orgue.objects.select_related("lieu"), pk=pk)
    contexte = {"orgue": objet, "retour": reverse("orgues_fiches"), "aujourdhui": localdate()}
    contexte["claviers"], contexte["accessoires"] = inventaire.lire_composition(objet.composition)
    if gere(request.user):
        contexte["entretiens"] = objet.entretien_set.select_related("facteur").prefetch_related("reservation_set")
    if gere(request.user) or request.user.has_perm("orgues.signaler"):
        siens = signalements_visibles(request.user).filter(orgue=objet)
        siens = siens.filter(principal=None) if gere(request.user) else siens  # les rattachés se lisent sous leur principal
        par_etat = {etat: [s for s in siens if s.etat == etat] for etat in Signalement.Etat}
        contexte["suivi"] = [(etat.label, etat == Signalement.Etat.REGLE, liste) for etat, liste in par_etat.items() if liste]
    return render(request, "orgues/orgue.html", contexte)


@droit("orgues.gerer_orgues")
def orgue_editer(request, pk=None):
    objet = get_object_or_404(Orgue, pk=pk) if pk else None
    champs = ["nom", "lieu", "facteur", "contact", "inventaire", "composition", "caracteristiques", "historique"]
    champs += ["consignes", "note"]
    form = modelform_factory(Orgue, form=OrgueForm, fields=champs)(request.POST or None, instance=objet)
    if form.is_valid():
        if "inventaire" in form.changed_data:  # ce n'est plus la source de ce qui avait été importé
            form.instance.importe_le = None
        enregistre = form.save()
        if not pk and enregistre.inventaire:
            return redirect("orgue_proposer_import", enregistre.pk)
        return redirect("orgue", enregistre.pk)
    retour = reverse("orgue", args=[pk]) if pk else reverse("orgues_fiches")
    if pk:
        return formulaire(request, form, _("Orgue"), retour)
    champ = form.fields["inventaire"]
    site = "inventaire-des-orgues.fr"
    champ.help_text = mark_safe(escape(champ.help_text).replace(site, lien_externe(f"https://{site}/", site)))
    repliees = [form[nom] for nom in ("facteur", "nouveau_facteur", "contact", "composition", "caracteristiques", "historique")]
    contexte = {"form": form, "titre": _("Nouvel orgue"), "retour": retour, "repliees": repliees, "ouvert": any(c.errors for c in repliees)}
    return render(request, "orgues/orgue_form.html", contexte)


@droit("orgues.gerer_orgues")
def orgue_proposer_import(request, pk):
    """Après la création d'un orgue dont le lien de l'Inventaire est saisi."""
    objet = get_object_or_404(Orgue, pk=pk)
    if not objet.inventaire:
        return redirect("orgue", pk)
    return render(request, "orgues/proposer_import.html", {"orgue": objet, "titre": _("Voulez-vous importer les informations de l'Inventaire ?")})


@require_POST
@droit("orgues.gerer_orgues")
def orgue_importer(request, pk):
    """Remplit la fiche depuis l'Inventaire des orgues. Ce que l'Inventaire ne dit pas reste en place."""
    objet = get_object_or_404(Orgue.objects.exclude(inventaire=""), pk=pk)
    if objet.rempli and request.POST.get("remplacer") != "1":  # remplie depuis l'affichage de la page
        messages.warning(request, _("Cette fiche est déjà remplie. Cliquez de nouveau sur « Importer » pour la remplacer."))
        return redirect("orgue", pk)
    try:
        textes = {nom: valeur for nom, valeur in inventaire.importer(objet.inventaire).items() if valeur}
    except inventaire.Injoignable:
        messages.error(request, _("L'Inventaire des orgues ne répond pas, ou cette fiche n'existe plus. Rien n'a été changé."))
        return redirect("orgue", pk)
    if not textes:
        messages.warning(request, _("Cette fiche est encore vide dans l'Inventaire. Rien n'a été changé."))
        return redirect("orgue", pk)
    for nom, valeur in textes.items():
        setattr(objet, nom, valeur)
    objet.importe_le = localdate()
    objet.save(update_fields=[*textes, "importe_le"])
    noms = ", ".join(str(Orgue._meta.get_field(nom).verbose_name) for nom in textes)
    messages.success(request, _("Importé : %s. Vérifiez, puis corrigez avec « Modifier ».") % noms)
    return redirect("orgue", pk)


@require_POST
@droit("orgues.gerer_orgues")
def orgue_archiver(request, pk):
    """Archivé, un orgue ne se réserve plus ; son histoire reste."""
    verrouiller(pk=pk)
    objet = get_object_or_404(Orgue, pk=pk)
    archive = request.POST.get("archive") == "1"
    if archive and objet.reservation_set.filter(refusee=False, fin__gte=now()).exists():
        messages.error(request, _("Cet orgue a des réservations à venir : annulez-les d'abord."))
    else:
        objet.archive = archive
        objet.save(update_fields=["archive"])
    return redirect("orgue", pk)


@droit("orgues.gerer_orgues")
def orgue_affiche(request, pk):
    """Affiche à imprimer pour la tribune, avec le QR code de la page publique de signalement de cet orgue."""
    objet = get_object_or_404(Orgue.objects.select_related("lieu"), pk=pk)
    if request.method == "POST":
        verrouiller(pk=pk)  # un archivage en cours
        objet.refresh_from_db()
        action = request.POST.get("action")
        if objet.archive:
            messages.error(request, _("Cet orgue est archivé : sa page publique est fermée."))
        elif action in ("activer", "changer"):
            objet.jeton_public = token_urlsafe(16)
            objet.save(update_fields=["jeton_public"])
        elif action == "desactiver":
            objet.jeton_public = ""
            objet.save(update_fields=["jeton_public"])
        return redirect("orgue_affiche", pk)
    adresse = request.build_absolute_uri(reverse("signaler_lien", args=[objet.jeton_public])) if objet.jeton_public else ""
    if adresse and "pdf" in request.GET:
        return FileResponse(affiche(objet, adresse), content_type="application/pdf", filename=f"{_('Affiche')} {objet.nom}.pdf")
    contexte = {"orgue": objet, "adresse": adresse, "qr": qr(adresse) if adresse else "", "retour": reverse("orgue", args=[pk])}
    return render(request, "orgues/affiche.html", contexte)


@droit("orgues.gerer_orgues")
def orgue_supprimer(request, pk):
    return supprimer(request, get_object_or_404(Orgue, pk=pk), "orgues_fiches")


# Entretien


def editer_entretien(request, objet):
    form = EntretienForm(request.POST or None, instance=objet)
    if form.is_valid():
        form.save()
        return redirect("orgue", objet.orgue_id)
    return formulaire(request, form, _("Entretien : %s") % objet.orgue, reverse("orgue", args=[objet.orgue_id]))


@droit("orgues.gerer_orgues")
def entretien_creer(request, pk):
    return editer_entretien(request, Entretien(orgue=get_object_or_404(Orgue, pk=pk), date=localdate()))


@droit("orgues.gerer_orgues")
def entretien_modifier(request, pk):
    return editer_entretien(request, get_object_or_404(Entretien, pk=pk))


@droit("orgues.gerer_orgues")
def entretien_supprimer(request, pk):
    objet = get_object_or_404(Entretien, pk=pk)
    return supprimer(request, objet, reverse("orgue", args=[objet.orgue_id]))


# Facteurs


@droit("orgues.gerer_orgues")
def facteurs(request):
    return render(request, "orgues/facteurs.html", {"facteurs": Facteur.objects.all(), "titre": _("Facteurs"), "retour": reverse("orgues_fiches")})


@droit("orgues.gerer_orgues")
def facteur_editer(request, pk=None):
    form = modelform_factory(Facteur, fields=["nom", "contact"])(request.POST or None, instance=get_object_or_404(Facteur, pk=pk) if pk else None)
    if form.is_valid():
        form.save()
        return redirect("facteurs")
    return formulaire(request, form, _("Facteur"), "facteurs")


@droit("orgues.gerer_orgues")
def facteur_supprimer(request, pk):
    return supprimer(request, get_object_or_404(Facteur, pk=pk), "facteurs")


# Signalements


def signaleur(vue):
    """Signaler suffit pour suivre les siens ; la gestion les voit tous."""

    @wraps(vue)
    def controlee(request, *args, **kwargs):
        if not request.user.has_perm("orgues.signaler") and not gere(request.user):
            raise PermissionDenied
        return vue(request, *args, **kwargs)

    return controlee


def signalements_visibles(utilisateur):
    """Tous pour qui gère les orgues ; pour les autres, les leurs."""
    rattaches = ("rattaches__auteur", "rattaches__photo_set", "rattaches__reservation__personne", "rattaches__reservation__exterieur")
    liste = Signalement.objects.select_related("orgue__lieu", "auteur", "reservation__personne", "reservation__exterieur").prefetch_related("photo_set", *rattaches)
    return liste if gere(utilisateur) else liste.filter(auteur=utilisateur)


# Valeurs vues dans l'adresse (anglais) pour les valeurs enregistrées.
GENRES_URL = {"problem": "probleme", "need": "besoin", "comment": "remarque"}
ETATS_URL = {"open": "ouvert", "in-progress": "cours", "resolved": "regle"}


@signaleur
def signalements(request):
    retenir(request)
    archives = request.GET.get("archived") == "1"
    liste = signalements_visibles(request.user).filter(archive=archives)
    if gere(request.user):
        liste = liste.filter(principal=None)  # les rattachés se lisent sous leur principal
    _retenus, filtre, menu = choisir(request, archives=gere(request.user))
    for nom, param, choix in (("genre", "kind", GENRES_URL), ("etat", "status", ETATS_URL)):
        if request.GET.get(param) in choix:
            filtre[nom] = choix[request.GET[param]]
    liste = liste.filter(**filtre)
    ident = request.GET.get("number", "").strip().lstrip("#")
    if ident:
        liste = liste.filter(pk=ident) if ident.isdecimal() else liste.none()
    adresse = request.GET.copy()
    adresse.pop("page", None)
    regles = Paginator(liste.filter(etat=Signalement.Etat.REGLE), 50).get_page(request.GET.get("page"))
    contexte = {
        "suivis": liste.exclude(etat=Signalement.Etat.REGLE),
        "page": regles,
        "archives": archives,
        "genre": filtre.get("genre") and request.GET["kind"],
        "etat": filtre.get("etat") and request.GET["status"],
        "ident": request.GET.get("number", ""),
        "genres": [(url, Signalement.Genre(v).label) for url, v in GENRES_URL.items()],
        "etats": [(url, Signalement.Etat(v).label) for url, v in ETATS_URL.items()],
        "filtres": adresse.urlencode(),
    } | menu
    return render(request, "orgues/signalements.html", contexte)


@signaleur
def signalement_creer(request):
    depart = {"orgue": request.GET.get("organ")}
    form = SignalementForm(
        request.POST or None, request.FILES or None, instance=Signalement(auteur=request.user), initial=depart, adresse=request.path
    )
    donnees = request.POST if form.is_bound else request.GET
    vise = form.fields["orgue"].queryset.filter(pk=donnees.get("organ") if donnees.get("organ", "").isdecimal() else 0).first()
    choix = precisions.proposer(vise, request.POST)
    if form.is_valid():
        form.instance.precisions = precisions.resumer(choix)
        objet = form.save()
        texte = plus_tard(lambda: _("%(personne)s signale : %(objet)s") % {"personne": request.user, "objet": objet})
        prevenir(titulaires("orgues.gerer_orgues"), request.user, texte, "signalements", importante=True)
        messages.success(request, _("Signalement envoyé : vous serez prévenu de la suite."))
        return redirect("signalements")
    contexte = {
        "form": form,
        "titre": _("Signaler"),
        "retour": request.session.get("retour") or reverse("signalements"),
        "choix": choix,
        "ouvert": bool(precisions.resumer(choix)),
    }
    return render(request, "orgues/signaler.html", contexte)


@signaleur
def photo(request, pk):
    objet = get_object_or_404(Photo.objects.filter(signalement__in=signalements_visibles(request.user)), pk=pk)
    try:
        contenu = objet.image.open()
    except FileNotFoundError:
        raise Http404
    return FileResponse(contenu, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@require_POST
@droit("orgues.gerer_orgues")
def signalement_archiver(request, pk):
    """Archivé, un sujet réglé quitte la liste ; il reste dans le suivi de l'orgue."""
    objet = get_object_or_404(Signalement, pk=pk)
    if objet.etat != Signalement.Etat.REGLE:
        messages.error(request, _("Seul un sujet réglé peut être archivé."))
    else:
        objet.archive = request.POST.get("archive") == "1"
        objet.save(update_fields=["archive"])
        objet.rattaches.update(archive=objet.archive)
    return redirect(request.session.get("retour") or "signalements")


@require_POST
@droit("orgues.gerer_orgues")
def signalement_fusionner(request, pk):
    """Rattache ce signalement à un autre du même orgue (le principal), ou le détache s'il n'en est plus. Rien n'est effacé."""
    objet = get_object_or_404(Signalement, pk=pk)
    cible = request.POST.get("principal", "")
    principal = None
    if cible:
        principal = Signalement.objects.filter(orgue=objet.orgue, principal=None, pk=cible if cible.isdecimal() and len(cible) < 19 else 0).exclude(pk=pk).first()
        if not principal:
            messages.error(request, _("Ce signalement ne peut pas être fusionné avec celui-là."))
            return redirect("signalement_suivre", pk)
    ids = [objet.pk, *objet.rattaches.values_list("pk", flat=True)] if principal else [objet.pk]
    Signalement.objects.filter(pk__in=ids).update(principal=principal)
    if principal:  # le principal décide de l'état
        Signalement.objects.filter(pk__in=ids).update(etat=principal.etat, archive=principal.archive)
        Signalement.dater_reglement(Signalement.objects.filter(pk__in=ids))
        messages.success(request, _("Signalement rattaché à « %s ».") % principal)
    else:
        messages.success(request, _("Signalement détaché."))
    return redirect("signalement_suivre", pk)


@droit("orgues.gerer_orgues")
def signalement_supprimer(request, pk):
    """Seulement ceux de la page publique : un inconnu peut y écrire n'importe quoi."""
    return supprimer(request, get_object_or_404(Signalement, pk=pk, auteur=None), "signalements")


@droit("orgues.gerer_orgues")
def signalement_suivre(request, pk):
    objet = get_object_or_404(Signalement.objects.select_related("orgue__lieu", "auteur", "reservation__personne", "reservation__exterieur"), pk=pk)
    form = modelform_factory(Signalement, fields=["etat", "notes"], widgets={"etat": PastilleUnique})(
        request.POST or None, instance=objet
    )
    if form.is_valid():
        form.save()
        if form.has_changed():
            objet.rattaches.update(etat=objet.etat, archive=objet.archive)
            Signalement.dater_reglement(objet.rattaches.all())
            texte = plus_tard(lambda: _("Votre signalement est suivi : %(objet)s (%(etat)s)") % {"objet": objet, "etat": objet.get_etat_display()})
            prevenir({objet.auteur, *(r.auteur for r in objet.rattaches.select_related("auteur"))}, request.user, texte, "signalements")
        return redirect("signalements")
    candidats = Signalement.objects.filter(orgue=objet.orgue, principal=None).exclude(pk=pk).select_related("orgue__lieu")
    contexte = {"form": form, "objet": objet, "titre": _("Suivre un signalement"), "retour": reverse("signalements"), "candidats": candidats}
    return render(request, "orgues/signalement.html", contexte)


# Utilisations proposées dans le formulaire public


@droit("socle.regler_orgues")
def usages(request):
    return render(request, "orgues/usages.html", {"usages": Usage.objects.all(), "retour": reverse("reglages_orgues")})


@droit("socle.regler_orgues")
def usage_editer(request, pk=None):
    form = modelform_factory(Usage, fields=["nom"])(request.POST or None, instance=get_object_or_404(Usage, pk=pk) if pk else None)
    if form.is_valid():
        form.save()
        return redirect("usages")
    return formulaire(request, form, _("Utilisation"), "usages")


@require_POST
@droit("socle.regler_orgues")
def usages_ranger(request):
    return ranger(request, Usage, "usages")


@droit("socle.regler_orgues")
def usage_supprimer(request, pk):
    return supprimer(request, get_object_or_404(Usage, pk=pk), "usages")
