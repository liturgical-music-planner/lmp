"""Notifications du planning, jamais envoyées à l'auteur du geste."""

from django.urls import reverse
from django.utils.timezone import now

from socle.droits import titulaires
from socle.langues import plus_tard
from socle.models import Notification


def avertir(acteur, couples, un, plusieurs=None, lien=True, importante=False, genre=Notification.Genre.PRESENCE):
    """`un`, `plusieurs` : textes différés, lus dans la langue de chacun. Offices publiés et à venir seulement. `couples` : (personne, office). Une seule notification par personne, même pour toute une série."""
    par_personne = {}
    for personne, office in couples:
        if personne and personne != acteur and office.publie and office.fin > now():
            par_personne.setdefault(personne, []).append(office)
    Notification.objects.envoyer(
        Notification(
            destinataire=personne,
            genre=genre,
            importante=importante,
            echeance=min(o.debut for o in offices),
            texte=plus_tard(lambda offices=offices: un % offices[0].resume() if len(offices) == 1 else plusieurs % len(offices)),
            lien=(reverse("office", args=[offices[0].pk]) if len(offices) == 1 else reverse("accueil")) if lien else "",
        )
        for personne, offices in par_personne.items()
    )


def avertir_responsables(acteur, office, texte, importante=False):
    couples = [(responsable, office) for responsable in titulaires("planning.affecter")]
    avertir(acteur, couples, plus_tard(lambda: texte.replace("%", "%%") + " : %s"), importante=importante, genre=Notification.Genre.EQUIPE)


def avis_absence(personne, texte, absence, importante=False):
    return Notification(
        destinataire=personne,
        texte=texte,
        lien=reverse("absences"),
        genre=Notification.Genre.ABSENCES,
        importante=importante,
        echeance=absence.debut,
    )


def avertir_valideurs(acteur, texte, absence):
    Notification.objects.envoyer(
        avis_absence(valideur, texte, absence, importante=True)
        for valideur in titulaires("planning.valider_absences")
        if valideur != acteur
    )
