"""Demandes d'orgue du formulaire public et réservations saisies par la gestion pour un nom tapé : durées de conservation (voir `socle.donnees`)."""

from django.db.models import Exists, OuterRef, Q
from django.utils.formats import date_format
from django.utils.timezone import localtime
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from socle.donnees import effacement, regle
from socle.langues import dans_chaque_langue
from socle.models import Notification

from .models import EFFACE, Photo, Reservation, Signalement

regle("orgue_refusee", _("Demande d'orgue refusée : effacée après"), 3)
regle("orgue_sans_reponse", _("Demande d'orgue sans réponse : effacée après le créneau"), 3)
regle("orgue_coordonnees", _("Demande acceptée ou réservation saisie par la gestion : e-mail, téléphone et note effacés après la dernière réservation acceptée (passée ou à venir) avec le même e-mail"), 3, _("Coordonnées d'une réservation d'orgue"))
regle("orgue_nom", _("Demande acceptée ou réservation saisie par la gestion : nom, et code calculé à partir de l'e-mail pour relier les demandes d'une même personne, effacés après la dernière réservation acceptée (passée ou à venir) avec le même e-mail ; précision, note et note après coup effacées après le créneau"), 12, _("Nom sur une réservation d'orgue"))
regle("signalement_regle", _("Signalement réglé : nom et photos effacés après son règlement (le texte reste)"), 12)


def refusees(limite):
    return Reservation.de_passages().filter(refusee=True).filter(Q(traitee_le__lt=limite) | Q(traitee_le__isnull=True, fin__lt=limite))


def sans_reponse(limite):
    return Reservation.de_passages().filter(acceptee=False, refusee=False, fin__lt=limite)


def coordonnees(limite):
    # Une réservation acceptée plus récente (ou à venir) de la même adresse garde les coordonnées.
    revenus = Reservation.de_passages().filter(acceptee=True, annulee=False, fin__gte=limite, email__gt="", email__iexact=OuterRef("email"))
    return Reservation.de_passages().filter(~Exists(revenus), acceptee=True, fin__lt=limite).exclude(email="", contact="", note="")


UTILISATEUR_EFFACE = _("(utilisateur effacé)")  # texte d'un signalement dont l'auteur est parti


def noms(limite):
    # Par l'empreinte : l'e-mail lui-même est souvent effacé avant le nom.
    revenus = Reservation.de_passages().filter(acceptee=True, annulee=False, fin__gte=limite, empreinte__gt="", empreinte=OuterRef("empreinte"))
    return Reservation.de_passages().filter(~Exists(revenus), acceptee=True, fin__lt=limite).exclude(groupe=EFFACE, empreinte="")


def precisions(limite):
    return Reservation.de_passages().filter(acceptee=True, fin__lt=limite).exclude(motif="", note="", suivi="")


def oublier_ailleurs(liste):
    """Le nom recopié hors des réservations : anciennes notifications et signalements rattachés. À appeler avant de l'effacer ici."""
    for r in liste.select_related("orgue__lieu"):
        # Jusqu'au jour seulement : la gestion a pu réduire les heures depuis.
        def texte():
            creneau = f"{r.orgue}, {date_format(localtime(r.debut), 'l j F Y')}, "
            return gettext("%(personne)s demande un orgue : %(creneau)s") % {"personne": r.groupe, "creneau": creneau}

        for debut in dans_chaque_langue(texte):  # chacun l'a reçue dans la sienne
            Notification.objects.filter(genre=Notification.Genre.ORGUES, texte__startswith=debut).delete()
    Signalement.objects.filter(reservation__in=[r.pk for r in liste]).update(nom="")


def supprimer(liste):
    oublier_ailleurs(liste)
    return liste.delete()[1].get("orgues.Reservation", 0)


def vider(champs):
    return lambda liste: liste.update(**champs())


def effacer_nom(liste):
    oublier_ailleurs(liste)
    return liste.update(groupe=EFFACE, empreinte="")


def effacer_demandeur(liste):
    """À la main, sans attendre les délais : les réservations choisies, à venir comprises. Les créneaux restent."""
    oublier_ailleurs(liste)
    return liste.update(email="", contact="", note="", groupe=EFFACE, motif="", suivi="", empreinte="")


effacement(_("Demandes refusées, à supprimer"), "orgue_refusee", refusees, supprimer)
effacement(_("Demandes sans réponse, à supprimer"), "orgue_sans_reponse", sans_reponse, supprimer)
effacement(_("Demandes acceptées et réservations saisies par la gestion : coordonnées à effacer"), "orgue_coordonnees", coordonnees, vider(lambda: {"email": "", "contact": "", "note": ""}))
effacement(_("Demandes acceptées et réservations saisies par la gestion : nom à effacer"), "orgue_nom", noms, effacer_nom)
effacement(_("Demandes acceptées et réservations saisies par la gestion : précision, note et note après coup à effacer"), "orgue_nom", precisions, vider(lambda: {"motif": "", "note": "", "suivi": ""}))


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
