"""Demandes d'orgue du formulaire public : durées de conservation (voir `socle.donnees`)."""

from django.db.models import Exists, OuterRef, Q
from django.utils.translation import gettext_lazy as _

from socle.donnees import effacement, regle

from .models import Photo, Reservation, Signalement

regle("orgue_refusee", "Demande d'orgue refusée : effacée après", 3)
regle("orgue_sans_reponse", "Demande d'orgue sans réponse : effacée après le créneau", 3)
regle("orgue_coordonnees", "Demande acceptée : e-mail, téléphone et note effacés après la dernière réservation acceptée (passée ou à venir) avec le même e-mail", 3)
regle("orgue_nom", "Demande acceptée : nom, et code calculé à partir de l'e-mail pour relier les demandes d'une même personne, effacés après la dernière réservation acceptée (passée ou à venir) avec le même e-mail ; précision, note et note après coup effacées après le créneau", 12)
regle("signalement_regle", "Signalement réglé : nom et photos effacés après son règlement (le texte reste)", 12)


def publiques():
    return Reservation.objects.filter(publique=True)


def refusees(limite):
    return publiques().filter(refusee=True).filter(Q(traitee_le__lt=limite) | Q(traitee_le__isnull=True, fin__lt=limite))


def sans_reponse(limite):
    return publiques().filter(acceptee=False, refusee=False, fin__lt=limite)


def coordonnees(limite):
    # Une réservation acceptée plus récente (ou à venir) de la même adresse garde les coordonnées.
    revenus = publiques().filter(acceptee=True, annulee=False, fin__gte=limite, email__gt="", email__iexact=OuterRef("email"))
    return publiques().filter(~Exists(revenus), acceptee=True, fin__lt=limite).exclude(email="", contact="", note="")


EFFACE = "(effacé)"  # marque aussi ce qui est déjà fait : la commande reste idempotente
UTILISATEUR_EFFACE = "(utilisateur effacé)"  # texte d'un signalement dont l'auteur est parti


def noms(limite):
    # Par l'empreinte : l'e-mail lui-même est souvent effacé avant le nom.
    revenus = publiques().filter(acceptee=True, annulee=False, fin__gte=limite, empreinte__gt="", empreinte=OuterRef("empreinte"))
    return publiques().filter(~Exists(revenus), acceptee=True, fin__lt=limite).exclude(groupe=EFFACE, empreinte="")


def precisions(limite):
    return publiques().filter(acceptee=True, fin__lt=limite).exclude(motif="", note="", suivi="")


def supprimer(liste):
    return liste.delete()[1].get("orgues.Reservation", 0)


def vider(champs):
    return lambda liste: liste.update(**champs())


effacement(_("Demandes refusées, à supprimer"), "orgue_refusee", refusees, supprimer)
effacement(_("Demandes sans réponse, à supprimer"), "orgue_sans_reponse", sans_reponse, supprimer)
effacement(_("Demandes acceptées : coordonnées à effacer"), "orgue_coordonnees", coordonnees, vider(lambda: {"email": "", "contact": "", "note": ""}))
effacement(_("Demandes acceptées : nom à effacer"), "orgue_nom", noms, vider(lambda: {"groupe": EFFACE, "empreinte": ""}))
effacement(_("Demandes acceptées : précision, note et note après coup à effacer"), "orgue_nom", precisions, vider(lambda: {"motif": "", "note": "", "suivi": ""}))


def signalements(limite):
    return Signalement.objects.filter(etat=Signalement.Etat.REGLE, regle_le__lt=limite).filter(~Q(nom="") | Q(photo__isnull=False)).distinct()


def effacer_signalements(liste):
    ids = list(liste.values_list("pk", flat=True))
    for photo in Photo.objects.filter(signalement__in=ids):
        photo.image.delete(save=False)  # le fichier d'abord, puis la ligne
        photo.delete()
    Signalement.objects.filter(pk__in=ids).update(nom="")
    return len(ids)


effacement(_("Signalements réglés : nom et photos à effacer"), "signalement_regle", signalements, effacer_signalements, lambda s: f"{s} ({s.date:%d/%m/%Y})")
