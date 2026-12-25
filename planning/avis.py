"""Notifications du planning, jamais envoyées à l'auteur du geste."""

import logging
from smtplib import SMTPRecipientsRefused

from django.conf import settings
from django.urls import reverse
from django.utils.timezone import now
from django.utils.translation import gettext as _
from django.utils.translation import override

from socle.droits import titulaires
from socle.emails import envoyer_compte
from socle.langues import langue_de, plus_tard
from socle.models import Notification

from .models import AvisEnAttente, Office, Poste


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


def tenues(offices):
    """{(office, personne): fonctions tenues}, en clés triées : la forme de `AvisEnAttente.fonctions`."""
    resultat = {}
    for p in Poste.objects.filter(office__in=offices).exclude(personne=None):
        resultat.setdefault((p.office_id, p.personne_id), set()).add(p.fonction_id)
    return {cle: sorted(fonctions) for cle, fonctions in resultat.items()}


def affecter_en_silence(acteur, poste, titulaire):
    """Affecte sans prévenir : retient ce que chacun croyait tenir, pour `prevenir`. Revenir au départ n'annonce rien."""
    office, ancien, avant = poste.office, poste.personne, tenues([poste.office_id])
    poste.affecter(titulaire)
    if not office.publie or office.est_passe:  # comme `avertir` ; un brouillon s'annonce à sa publication
        return
    apres = tenues([office.pk])
    for personne in {ancien, poste.personne} - {None, acteur}:
        cle = (office.pk, personne.pk)
        avis = AvisEnAttente.objects.get_or_create(office=office, personne=personne, defaults={"fonctions": avant.get(cle, [])})[0]
        if avis.fonctions == apres.get(cle, []):
            avis.delete()


def en_attente(acteur):
    """{personne: (prévus, retirés, changés)} : les offices à annoncer, parmi ceux que l'acteur voit.

    shortcut: un changement refait ailleurs entre-temps, donc déjà annoncé, l'est une seconde fois ; à revoir si cela gêne."""
    visibles = Office.objects.visibles(acteur).filter(publie=True, fin__gt=now())
    lignes = AvisEnAttente.objects.filter(office__in=visibles, personne__is_active=True).select_related("personne", "office__type")
    lignes = list(lignes.order_by("office__debut", "office", "pk"))
    apres = tenues({a.office_id for a in lignes})
    resultat = {}
    for a in lignes:
        fonctions = apres.get((a.office_id, a.personne_id), [])
        if fonctions == a.fonctions or (fonctions and a.office.annule):  # office annulé : déjà annoncé, plus rien de prévu
            continue
        rang = 0 if not a.fonctions else 1 if not fonctions else 2
        resultat.setdefault(a.personne, ([], [], []))[rang].append(a.office)
    return resultat


def recapitulatif(prevus, retires, changes):
    def liste(offices):
        return " ; ".join(o.resume() for o in offices)

    lignes = [
        prevus and _("Votre présence est prévue : %s") % liste(prevus),
        retires and _("Votre présence n'est plus prévue : %s") % liste(retires),
        changes and _("Votre poste a changé : %s") % liste(changes),
    ]
    return "\n".join(filter(None, lignes))


def prevenir(acteur):
    """Annonce tout ce qui attend : une seule notification par personne. Renvoie celles qui sont parties."""
    avis = []
    for personne, (prevus, retires, changes) in en_attente(acteur).items():
        offices = prevus + retires + changes
        avis.append(
            Notification(
                destinataire=personne,
                genre=Notification.Genre.PRESENCE,
                importante=bool(retires or changes),
                echeance=min(o.debut for o in retires + changes or prevus),
                texte=plus_tard(lambda listes=(prevus, retires, changes): recapitulatif(*listes)),
                lien=reverse("office", args=[offices[0].pk]) if len(offices) == 1 else reverse("accueil"),
            )
        )
    AvisEnAttente.objects.filter(office__in=Office.objects.visibles(acteur)).delete()
    return Notification.objects.envoyer(avis)


def envoyer_par_mail(avis, sujet="", libelle=""):
    """Un e-mail par notification. Renvoie les personnes non jointes.

    shortcut: envoi pendant la requête, un message après l'autre ; une tâche de fond si les équipes dépassent la centaine."""
    echecs = []
    avis = [a for a in avis if a.destinataire.is_active and a.destinataire.email]
    for i, a in enumerate(avis):
        adresse = settings.URL_PUBLIQUE + a.lien
        try:
            with override(langue_de(a.destinataire)):
                envoyer_compte("presences", a.destinataire.email, str(sujet) or _("Vos présences aux offices"), f"{a.texte}\n\n{adresse}", adresse, str(libelle) or _("Voir mes offices"))
        except OSError as e:
            # Le message d'une erreur SMTP peut citer l'adresse : on n'en garde que le genre.
            logging.getLogger(__name__).error("Récapitulatif des présences non envoyé (%s)", type(e).__name__)
            if not isinstance(e, SMTPRecipientsRefused):  # serveur en panne : inutile d'attendre pour chacun
                return echecs + [reste.destinataire for reste in avis[i:]]
            echecs.append(a.destinataire)
    return echecs
