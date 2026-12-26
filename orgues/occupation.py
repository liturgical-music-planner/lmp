"""Occupation d'un orgue : les offices de son lieu et des lieux qui l'occupent, lus dans le planning et jamais recopiés, et les réservations."""

from datetime import timedelta

from django.contrib import messages
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.timezone import localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from planning.models import Office
from socle.droits import titulaires
from socle.langues import plus_tard
from socle.models import Instance, Lieu, Notification

from .models import Orgue, Reservation


def marges(instance):
    return timedelta(minutes=instance.orgue_avant), timedelta(minutes=instance.orgue_apres)


def verrouiller(**filtre):
    """Une seule décision à la fois pour ces orgues, et ceux des lieux qui les occupent : deux personnes ne peuvent pas obtenir le même créneau."""
    vises = Orgue.objects.filter(**filtre)
    lies = Orgue.objects.filter(lieu__occupe_aussi__in=vises.values("lieu"))
    list(Orgue.objects.select_for_update(of=["self"]).filter(Q(pk__in=vises.values("pk")) | Q(pk__in=lies.values("pk"))).order_by("pk"))


def prises(orgues, occupants):
    """Filtre des réservations qui prennent ces orgues : les leurs, et celles des orgues d'un autre lieu qui occupe le leur."""
    ailleurs = {lieu for o in orgues for lieu in occupants[o.lieu_id] - {o.lieu_id}}
    return Q(orgue__in=orgues) | Q(orgue__lieu__in=ailleurs)


def chercher_genes(reservations, instance):
    """Donne à chaque réservation ce qui la chevauche : `offices`, temps libre autour compris, et `autres` réservations."""
    if not reservations:
        return
    avant, apres = marges(instance)
    debut, fin = min(r.debut for r in reservations), max(r.fin for r in reservations)
    occupants, orgues = Lieu.occupants(), {r.orgue for r in reservations}
    lieux = set().union(*(occupants[o.lieu_id] for o in orgues))
    offices = Office.objects.filter(annule=False, lieu__in=lieux, debut__lt=fin + avant, fin__gt=debut - apres)
    offices = list(offices.select_related("type"))
    autres = Reservation.objects.filter(prises(orgues, occupants), acceptee=True, debut__lt=fin, fin__gt=debut)
    autres = list(autres.select_related("personne", "exterieur", "orgue__lieu"))
    for r in reservations:
        siens = occupants[r.orgue.lieu_id]
        r.offices = [o for o in offices if o.lieu_id in siens and o.debut - avant < r.fin and o.fin + apres > r.debut]
        ailleurs = siens - {r.orgue.lieu_id}  # deux orgues du même lieu ne se gênent pas
        r.autres = [
            x
            for x in autres
            if (x.orgue_id == r.orgue_id or x.orgue.lieu_id in ailleurs) and x.pk != r.pk and x.debut < r.fin and x.fin > r.debut
        ]


def reservations_occupees(reservation):
    """Réservations acceptées des lieux que celui de cet orgue occupe : elles n'interdisent rien, on les signale."""
    occupants, lieu = Lieu.occupants(), reservation.orgue.lieu_id
    occupes = {pk for pk, siens in occupants.items() if lieu in siens} - occupants[lieu]  # occupation réciproque : déjà dans `autres`
    memes_heures = Reservation.objects.filter(orgue__lieu__in=occupes, acceptee=True, debut__lt=reservation.fin, fin__gt=reservation.debut)
    return list(memes_heures.exclude(pk=reservation.pk).select_related("orgue__lieu"))


def vaguement(genes, reservation):
    """Pour qui n'a pas de compte : seulement de quand à quand l'orgue est pris autour du créneau, sans dire par quoi ni combien de fois."""
    blocs = []
    for debut, fin, _nom in sorted(genes):
        if blocs and debut <= blocs[-1][1]:  # chevauche ou touche le précédent
            blocs[-1][1] = max(blocs[-1][1], fin)
        else:
            blocs.append([debut, fin])
    textes = []
    for debut, fin in blocs:
        avant, apres = debut < reservation.debut, fin > reservation.fin
        depuis, jusqua = _("depuis %s") % f"{localtime(debut):%H:%M}", _("jusqu'à %s") % f"{localtime(fin):%H:%M}"
        textes.append(depuis if avant and not apres else jusqua if apres and not avant else f"{depuis}, {jusqua}")
    return textes


def decrire_genes(reservation, utilisateur, instance):
    """En clair, sans révéler un office que cette personne ne voit pas, ni qui a réservé."""
    avant, apres = marges(instance)
    # Sans compte (un extérieur par son lien), aucun office n'est visible : tous s'affichent « occupé ».
    visibles = set(Office.objects.visibles(utilisateur).filter(pk__in=[o.pk for o in reservation.offices])) if utilisateur.is_authenticated else set()
    genes = [(o.debut - avant, o.fin + apres, str(o) if o in visibles else _("occupé")) for o in reservation.offices]
    genes += [(x.debut, x.fin, _("réservé")) for x in reservation.autres]
    if not utilisateur.is_authenticated:
        return " ; ".join(vaguement(genes, reservation))
    return ", ".join(f"{localtime(d):%H:%M} – {localtime(f):%H:%M} ({nom})" for d, f, nom in sorted(genes))


def controler_offices(request, offices):
    """Offices créés, déplacés ou rétablis (voir `planning.complements`) : renvoie ce qui l'interdit, sinon prévient."""
    offices = [o for o in offices if o.lieu_id and not o.annule and o.fin > now()]
    if not offices:
        return []
    instance = Instance.objects.get()
    avant, apres = marges(instance)
    pris = {o.lieu_id for o in offices}
    lieux = {lieu for lieu, occupants in Lieu.occupants().items() if occupants & pris}
    verrouiller(lieu__in=lieux)
    reservations = list(
        Reservation.objects.filter(
            acceptee=True,
            orgue__lieu__in=lieux,
            debut__lt=max(o.fin for o in offices) + apres,
            fin__gt=max(now(), min(o.debut for o in offices) - avant),
        ).select_related("orgue__lieu", "personne")
    )
    chercher_genes(reservations, instance)
    changes = {o.pk for o in offices}
    genees = [r for r in reservations if any(o.pk in changes for o in r.offices)]
    if not genees:
        return []
    if instance.orgue_conflits == Instance.Conflits.BLOQUER:
        return [_("L'orgue est déjà réservé : %s") % r for r in genees]
    genre = {"genre": Notification.Genre.ORGUES, "importante": True}
    avis = [
        Notification(destinataire=r.personne, texte=plus_tard(lambda r=r: _("Votre réservation d'orgue est en conflit avec un office : %s") % r), lien=reverse("orgues"), echeance=r.debut, **genre)
        for r in genees
        if r.personne and r.personne != request.user
    ]
    n = len(genees)
    texte = plus_tard(lambda: ngettext("%d réservation d'orgue en conflit avec un office.", "%d réservations d'orgue en conflit avec un office.", n) % n)
    prevenus = [p for p in titulaires("orgues.gerer_orgues") if p != request.user]
    premier = min(r.debut for r in genees)
    avis += [Notification(destinataire=p, texte=texte, lien=reverse("orgues_demandes"), echeance=premier, **genre) for p in prevenus]
    Notification.objects.envoyer(avis)
    for r in genees:
        messages.warning(request, _("L'orgue était réservé, la réservation est en conflit : %s") % r)
    return []


def creneaux(request, exterieur, jeton):
    """Ajouté à la page du lien d'un extérieur : ses propres créneaux, et rien d'autre. Qui peut réserver voit aussi ses demandes."""
    liste = Reservation.objects.filter(exterieur=exterieur, fin__gte=now()).select_related("orgue__lieu")
    if not exterieur.peut_reserver_orgue:
        liste = liste.exclude(acceptee=False, refusee=False)
    if not liste and not exterieur.peut_reserver_orgue:
        return ""
    contexte = {"creneaux": liste, "jeton": jeton, "peut": exterieur.peut_reserver_orgue}
    return render_to_string("orgues/_creneaux.html", contexte, request)
