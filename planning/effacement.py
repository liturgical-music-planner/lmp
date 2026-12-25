"""Absences passées : durée de conservation (voir `socle.donnees`)."""

from django.utils.translation import gettext_lazy as _
from django.utils.timezone import localdate

from socle.donnees import effacement, regle
from socle.langues import plus_tard

from django.db.models import Q

from .models import Absence, Autorisation, Candidature, Habitude, Lien, Office, Poste

regle("lien_expire", _("Lien d'accès expiré : effacé après son expiration"), 1)
regle("absence_passee", _("Absence passée : effacée (avec son motif) après"), 12)
regle("autorisation_majeur", _("Autorisation d'un mineur devenu majeur : document effacé après ses 18 ans"), 1)
regle("office_ancien", _("Office passé : personnes affectées et notes effacées après (l'office et son programme restent)"), 24)


def passees(limite):
    return Absence.objects.filter(fin__lt=limite).select_related("personne")


effacement(
    _("Absences passées, à supprimer"),
    "absence_passee",
    passees,
    lambda liste: liste.delete()[1].get("planning.Absence", 0),
    lambda a: f"{a.personne} {a}",
)


effacement(
    _("Liens d'accès expirés, à supprimer"),
    "lien_expire",
    lambda limite: Lien.objects.filter(expire__lt=limite).select_related("personne", "exterieur"),
    lambda liste: liste.delete()[1].get("planning.Lien", 0),
    lambda lien: f"{lien.personne or lien.exterieur} ({lien.get_nature_display()})",
)


def anciens_offices(limite):
    # notes vidées, personnes retirées des postes (le poste reste), candidatures supprimées
    return Office.objects.filter(fin__lt=limite).filter(
        ~Q(note="") | ~Q(note_reunion="") | Q(poste__personne__isnull=False) | Q(poste__exterieur__isnull=False) | Q(candidature__isnull=False)
    ).distinct()


def effacer_offices(liste):
    ids = list(liste.values_list("pk", flat=True))
    Poste.objects.filter(office__in=ids).update(personne=None, exterieur=None, confirme=False)
    Candidature.objects.filter(office__in=ids).delete()
    Office.objects.filter(pk__in=ids).update(note="", note_reunion="")
    return len(ids)


effacement(_("Anciens offices : personnes et notes à effacer"), "office_ancien", anciens_offices, effacer_offices, str)
effacement(
    _("Habitudes d'affectation terminées, à supprimer"),
    "office_ancien",
    lambda limite: Habitude.objects.filter(fin__lt=localdate(limite)).select_related("personne", "exterieur", "fonction", "type"),
    lambda liste: liste.delete()[1].get("planning.Habitude", 0),
)


def devenus_majeurs(limite):
    jour = localdate(limite)  # date locale : la date UTC est celle de la veille juste après minuit
    return Autorisation.objects.filter(Q(personne__majeur_le__lte=jour) | Q(exterieur__majeur_le__lte=jour)).select_related("personne", "exterieur")


def effacer_autorisations(liste):
    """Alerte les responsables, puis efface : la personne donne désormais son propre accord. Fiche et mineur : la case reste, sans effet."""
    from socle.droits import titulaires
    from socle.models import Notification

    faits = 0
    for a in list(liste):
        texte = plus_tard(lambda: _("%s a 18 ans : l'autorisation de ses responsables est effacée ; demandez-lui son propre accord.") % a.titulaire)
        Notification.objects.envoyer(
            Notification(destinataire=r, texte=texte, genre=Notification.Genre.EQUIPE, importante=True) for r in titulaires("planning.gerer_autorisation_mineur")
        )
        a.delete()
        faits += 1
    return faits


effacement(
    _("Autorisations de mineurs devenus majeurs, à effacer"),
    "autorisation_majeur",
    devenus_majeurs,
    effacer_autorisations,
    lambda a: f"{a} ({a.titulaire})",
)
