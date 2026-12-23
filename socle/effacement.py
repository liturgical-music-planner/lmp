"""Notifications et sessions : durées de conservation (voir `socle.donnees`)."""

from django.contrib.sessions.models import Session
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from .donnees import effacement, regle
from .models import Notification

regle("notification_lue", _("Notification lue : effacée après"), 1)
regle("notification_ancienne", _("Notification, lue ou non : effacée après"), 3)
regle("session_expiree", _("Session de connexion expirée : effacée après son expiration"), 1)


def supprimer(modele):
    return lambda liste: liste.delete()[1].get(modele, 0)


effacement(
    _("Notifications lues, à supprimer"),
    "notification_lue",
    lambda limite: Notification.objects.filter(lue=True, date__lt=limite).select_related("destinataire"),
    supprimer("socle.Notification"),
    lambda n: f"{n.destinataire} : {n.texte[:60]}",
)
effacement(
    _("Notifications anciennes, à supprimer"),
    "notification_ancienne",
    lambda limite: Notification.objects.filter(date__lt=limite).select_related("destinataire"),
    supprimer("socle.Notification"),
    lambda n: f"{n.destinataire} : {n.texte[:60]}",
)
effacement(
    _("Sessions expirées, à supprimer"),
    "session_expiree",
    lambda limite: Session.objects.filter(expire_date__lt=limite),
    supprimer("sessions.Session"),
    lambda s: _("expirée le %s") % f"{s.expire_date:%d/%m/%Y}",
)
