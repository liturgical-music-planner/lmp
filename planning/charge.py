"""Règles de charge : elles avertissent qu'une personne sert trop, sans jamais bloquer."""

from collections import defaultdict
from datetime import timedelta

from django.utils.formats import date_format
from django.utils.timezone import localdate
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from socle.models import Instance, trier

from .models import Exterieur, Poste


def debut_semaine(jour, reglage):
    """`reglage` : un compte ou l'instance."""
    return jour - timedelta(days=(jour.weekday() - reglage.debut_semaine) % 7)


def depassements(offices, tous=False, seul=None):
    """{office.pk: {personne: [règles dépassées]}} pour les personnes affectées à ces offices.

    `tous` : pour chaque personne qui sert aux alentours, comme si elle y était affectée aussi.
    `seul` : pour cette personne uniquement.
    """
    offices = [o for o in offices if not o.annule]
    if not offices:
        return {}
    marge = timedelta(days=8)  # une semaine entière de part et d'autre
    periode = (min(o.debut for o in offices) - marge, max(o.debut for o in offices) + marge)
    postes = Poste.objects.exclude(personne=None, exterieur=None).filter(office__annule=False, office__debut__range=periode)
    if seul:
        postes = postes.filter(**{"exterieur" if isinstance(seul, Exterieur) else "personne": seul})
    agendas = defaultdict(dict)
    for poste in postes.select_related("office", "personne", "exterieur"):
        agendas[poste.titulaire][poste.office_id] = poste.office
    instance = Instance.objects.get()
    resultat = {o.pk: {} for o in offices}
    for personne, agenda in agendas.items():
        limites = personne.limites(instance)
        for office in offices:
            if tous or office.pk in agenda:
                textes = controler(office, (agenda | {office.pk: office}).values(), limites, instance)
                if textes:
                    resultat[office.pk][personne] = textes
    return resultat


def par_personne(charge):
    """[(personne, règles dépassées)] : chaque règle une seule fois, dans l'ordre alphabétique des personnes."""
    regles = defaultdict(dict)
    for personnes in charge.values():
        for personne, textes in personnes.items():
            regles[personne] |= dict.fromkeys(textes)
    return [(p, list(regles[p])) for p in trier(regles)]


def controler(office, services, limites, instance):
    """Les textes portent leur date : le même dépassement s'écrit pareil depuis chacun de ses offices."""

    def ecrire(date):
        return date_format(date, "j F")

    textes = []
    jour = localdate(office.debut)
    avant = max((o for o in services if o.fin <= office.debut), key=lambda o: o.fin, default=None)
    apres = min((o for o in services if o.debut >= office.fin), key=lambda o: o.debut, default=None)
    for premier, second in ((avant, office), (office, apres)):
        if not premier or not second or localdate(premier.debut) == localdate(second.debut):
            continue
        repos = second.debut - premier.fin
        if repos < timedelta(hours=limites["repos_heures"]):
            heures, minutes = divmod(int(repos.total_seconds()) // 60, 60)
            textes.append(
                _("%(repos)s de repos entre le %(avant)s et le %(apres)s (minimum %(minimum)d h)")
                % {
                    "repos": f"{heures} h {minutes:02}" if minutes else f"{heures} h",
                    "avant": ecrire(localdate(premier.debut)),
                    "apres": ecrire(localdate(second.debut)),
                    "minimum": limites["repos_heures"],
                }
            )
    dates = [localdate(o.debut) for o in services]
    n, maximum = dates.count(jour), limites["services_jour"]
    if maximum and n > maximum:
        textes.append(_("%(n)d services le %(jour)s (maximum %(maximum)d)") % {"n": n, "jour": ecrire(jour), "maximum": maximum})
    lundi = debut_semaine(jour, instance)
    dates = [d for d in dates if lundi <= d < lundi + timedelta(days=7)]
    n, maximum = len(dates), limites["services_semaine"]
    if maximum and n > maximum:
        textes.append(
            _("%(n)d services la semaine du %(jour)s (maximum %(maximum)d)")
            % {"n": n, "jour": ecrire(lundi), "maximum": maximum}
        )
    n, minimum = 7 - len(set(dates)), limites["jours_repos"]
    if n < minimum:
        texte = ngettext(
            "%(n)d jour de repos la semaine du %(jour)s (minimum %(minimum)d)",
            "%(n)d jours de repos la semaine du %(jour)s (minimum %(minimum)d)",
            n,
        )
        texte = texte if n else _("aucun jour de repos la semaine du %(jour)s (minimum %(minimum)d)")
        textes.append(texte % {"n": n, "jour": ecrire(lundi), "minimum": minimum})
    return textes
