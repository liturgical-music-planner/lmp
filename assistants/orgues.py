"""Orgues, réservations et demandes. Ni coordonnées (facteur, demandeur), ni e-mail envoyé."""

from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.utils.timezone import localtime, now

from orgues import views
from orgues.forms import ReservationForm
from orgues.models import Orgue, Reservation
from orgues.occupation import chercher_genes, decrire_genes, prises
from socle.models import Instance, Lieu

from .chants import ID
from .formulaires import actuel, soumettre
from .lecture import JOUR, periode
from .offices import HEURE, PERSONNE
from .outils import ErreurOutil, outil

VOIR = "orgues.voir_orgues"  # réserver ou gérer : la page le contrôle
GERER = "orgues.gerer_orgues"
SANS_EMAIL = {"envoi": "0"}  # comme « ne pas envoyer » dans la page : la gestion prévient elle-même
CHAMPS = {
    "orgue": ID, "date": JOUR, "de": HEURE, "a": HEURE,
    "nature": {"type": "string", "enum": Reservation.Nature.values, "description": "« travail » si absent."},
    "motif": {"type": "string", "description": "Précision, pour « autre »."},
    "note": {"type": "string", "maxLength": 300, "description": "Visible par la personne qui a réservé et par la gestion."},
    "personne": PERSONNE | {"description": "Pour quelqu'un d'autre (gestion seulement) : « u12 » (compte) ou « e3 » (extérieur)."},
    "groupe": {"type": "string", "description": "Autre personne ou groupe, par son nom (gestion seulement)."},
}


def _decrire(r, compte):
    [r] = views.avec_noms([r], compte)
    d = {
        "id": r.pk, "orgue": r.orgue_id, "nom_orgue": str(r.orgue), "debut": localtime(r.debut).isoformat(), "fin": localtime(r.fin).isoformat(),
        "nature": r.nature, "acceptee": r.acceptee, "n_a_pas_eu_lieu": r.annulee, "pour": str(r.qui or ""),
    }
    return d | {"motif": r.motif, "note": r.note, "suivi": r.suivi} if r.ouvrable else d


def _a_prevenir(r):
    return bool(r.groupe or r.email)


@outil("Lister les orgues", "Orgues en service : lieu, facteur et composition.", droit=VOIR)
def lister_orgues(compte):
    return {"orgues": [{"id": o.pk, "nom": o.nom, "lieu": o.lieu_id, "nom_lieu": str(o.lieu), "facteur": o.facteur, "composition": o.composition} for o in Orgue.objects.filter(archive=False).select_related("lieu")]}


@outil(
    "Lister les réservations d'orgue",
    "Créneaux entre deux dates comprises (92 jours au plus), demandes en attente visibles par le compte comprises. Avec « orgue », y compris celles d'un autre lieu qui occupe le sien. Les offices célébrés dans le lieu, ou dans un lieu qui l'occupe (« occupe_aussi » de reperes_planning), occupent aussi l'orgue : voir lister_offices.",
    droit=VOIR, parametres={"debut": JOUR, "fin": JOUR, "orgue": ID}, requis=["debut", "fin"],
)
def lister_reservations(compte, debut, fin, orgue=None):
    debut, fin = periode(debut, fin)
    liste = Reservation.objects.filter(refusee=False, debut__date__gte=debut, debut__date__lte=fin).select_related(*views.COMPLETES)
    if orgue:
        liste = liste.filter(prises(Orgue.objects.filter(pk=orgue), Lieu.occupants()))
    if not views.gere(compte):
        liste = liste.filter(Q(acceptee=True) | Q(personne=compte))
    return {"reservations": [_decrire(r, compte) for r in liste]}


@outil("Lister les demandes d'orgue", "Demandes à venir en attente de réponse, et ce qui occupe déjà l'orgue à ce moment.", droit=GERER)
def lister_demandes_orgue(compte):
    demandes, instance = list(Reservation.objects.filter(acceptee=False, refusee=False, fin__gte=now()).select_related(*views.COMPLETES)), Instance.objects.get()
    chercher_genes(demandes, instance)
    return {"demandes": [_decrire(r, compte) | {"formulaire_public": r.publique, "deja_pris": decrire_genes(r, compte, instance) if r.offices or r.autres else ""} for r in demandes]}


def _pour(compte, champs):
    """« personne » et « groupe » vers les champs du formulaire, qui s'excluent."""
    if not champs.keys() & {"personne", "groupe"}:
        return champs
    if not views.gere(compte):
        raise PermissionDenied
    cle, groupe = champs.get("personne", ""), champs.get("groupe", "")
    if cle and (cle[0] not in "ue" or not cle[1:].isdecimal()):
        raise ErreurOutil("« personne » : clé attendue, « u12 » ou « e3 ».")
    return champs | {"personne": cle[1:] if cle[:1] == "u" else "", "exterieur": cle[1:] if cle[:1] == "e" else "", "groupe": groupe}


@outil(
    "Réserver un orgue", "Pour le compte, ou pour quelqu'un d'autre s'il gère les orgues. Selon ses droits et les réglages, c'est accepté d'emblée ou soumis à la gestion.",
    droit=VOIR, ecrit=True, parametres=CHAMPS, requis=["orgue", "date", "de", "a"],
)
def reserver_orgue(compte, **champs):
    textes = soumettre(compte, views.reservation_creer, None, {"nature": Reservation.Nature.TRAVAIL} | _pour(compte, champs))
    r = Reservation.objects.filter(orgue=champs["orgue"]).select_related(*views.COMPLETES).latest("pk")  # la vue a verrouillé l'orgue : c'est la nôtre
    return _decrire(r, compte) | {"avertissements": textes}


@outil(
    "Modifier une réservation d'orgue", "Change les seuls champs donnés d'une réservation à venir. Déplacée par qui ne gère pas les orgues, elle peut redevenir une demande.",
    droit=VOIR, ecrit=True, parametres={"id": ID} | CHAMPS, requis=["id"],
)
def modifier_reservation(compte, id, **champs):
    permises = Q() if views.gere(compte) else Q(personne=compte)
    form = ReservationForm(instance=Reservation.objects.get(permises, pk=id, refusee=False), demandeur=compte, gere=views.gere(compte))
    textes = soumettre(compte, views.reservation_modifier, id, actuel(form) | _pour(compte, champs) | SANS_EMAIL)
    r = Reservation.objects.select_related(*views.COMPLETES).get(pk=id)
    return _decrire(r, compte) | {"avertissements": textes, "demandeur_a_prevenir": views.gere(compte) and _a_prevenir(r)}


@outil(
    "Annuler une réservation d'orgue", "Supprime une réservation ou une demande à venir. « demandeur_a_prevenir » : sans compte, il n'apprend rien si on ne le prévient pas.",
    droit=VOIR, ecrit=True, parametres={"id": ID}, requis=["id"],
)
def annuler_reservation(compte, id):
    r = Reservation.objects.filter(pk=id).first()
    soumettre(compte, views.reservation_annuler, id, SANS_EMAIL)
    return {"annulee": id, "demandeur_a_prevenir": _a_prevenir(r)}


@outil(
    "Répondre à une demande d'orgue",
    "Accepte, au besoin avec des heures réduites, ou refuse. Un compte est prévenu dans l'application. Aucun e-mail ne part : si « demandeur_a_prevenir » est vrai, dire à la personne de le prévenir elle-même.",
    droit=GERER, ecrit=True,
    parametres={"id": ID, "accepter": {"type": "boolean"}, "motif": {"type": "string", "maxLength": 300, "description": "Montré au demandeur."}, "de": HEURE, "a": HEURE},
    requis=["id", "accepter"],
)
def traiter_demande_orgue(compte, id, accepter, motif="", de="", a=""):
    if not Reservation.objects.filter(pk=id, acceptee=False, refusee=False).exists():
        raise ErreurOutil("Demande introuvable, ou déjà traitée.")
    textes = soumettre(compte, views.reservation_traiter, id, {"accepte": accepter, "motif": motif, "de": de, "a": a} | SANS_EMAIL)
    r = Reservation.objects.select_related(*views.COMPLETES).get(pk=id)
    if not (r.acceptee if accepter else r.refusee):
        raise ErreurOutil(" ".join(textes) or "Cette demande n'a pas pu être traitée.")
    return _decrire(r, compte) | {"avertissements": textes, "demandeur_a_prevenir": _a_prevenir(r)}
