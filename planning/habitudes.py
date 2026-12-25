"""Habitudes gardées (« tous les mardis à la messe de 10 h, c'est Paul ») : elles donnent les postes vides, sans jamais remplacer ni prévenir.

Elles servent à leur création et quand un office arrive ou change de date, d'heure ou de type : un poste refusé ou libéré ensuite reste donc libre."""

from django.utils.translation import gettext as _

from . import masse
from .avis import affecter_en_silence
from .models import Exterieur, Habitude, Poste
from .views import verrou


def plan(habitude, offices):
    """Une ligne (`masse.Ligne`) par office de ce queryset que l'habitude concerne, sans rien enregistrer."""
    concernes = habitude.offices(offices).select_related("type").prefetch_related("poste_set").order_by("debut", "pk")
    lignes = masse.plan_affectation(list(concernes), habitude.fonction, habitude.titulaire)
    if lignes and masse.cle(habitude.titulaire) not in masse.competents(habitude.fonction):  # fonction retirée ou compte désactivé
        for l in lignes:
            l.motif = l.motif or _("n'a plus cette fonction")
    return lignes


def appliquer(acteur, offices, habitudes=None):
    """Renvoie le nombre d'affectations et les (habitude, ligne) impossibles. Sans `habitudes` : toutes, la plus ancienne d'abord."""
    if habitudes is None:
        habitudes = Habitude.objects.filter(type__in=offices.values("type")).order_by("pk")
        habitudes = list(habitudes.select_related("fonction", "type", "personne", "exterieur"))
    if not habitudes:
        return 0, []
    verrou()
    faites, impossibles = 0, []
    for h in habitudes:  # l'une après l'autre : la suivante tient compte de ce qui vient d'être enregistré
        for l in plan(h, offices):
            if l.possible:
                affecter_en_silence(acteur, l.poste, h.titulaire)
                faites += 1
            elif not l.deja:
                impossibles.append((h, l))
    return faites, impossibles


def postes(habitude, offices):
    """Ceux de ces offices que la personne tient à ce rôle, qu'ils lui viennent ou non de l'habitude."""
    champ = "exterieur" if isinstance(habitude.titulaire, Exterieur) else "personne"
    siens = Poste.objects.filter(office__in=offices, fonction=habitude.fonction, **{champ: habitude.titulaire})
    return siens.select_related("office", "personne", "exterieur")


def retirer(acteur, habitude, offices):
    for poste in postes(habitude, offices):
        affecter_en_silence(acteur, poste, None)
