"""Deux offices au même moment dans le même lieu, ou dans deux lieux liés : on avertit, sans jamais bloquer."""

from django.contrib import messages
from django.utils.timezone import localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from socle.models import Lieu

from .models import Office

MONTRES = 5  # une série peut en avoir des centaines


def genes(offices):
    """Les autres offices prévus en même temps que ceux-ci, enregistrés ou non, quand l'un des deux lieux occupe l'autre."""
    offices = [o for o in offices if o.lieu_id and not o.annule and o.fin > now()]
    if not offices:
        return []
    occupants = Lieu.occupants()
    autres = Office.objects.filter(
        annule=False, lieu__isnull=False, debut__lt=max(o.fin for o in offices), fin__gt=min(o.debut for o in offices)
    )
    return [
        a
        for a in autres.select_related("type", "lieu").order_by("debut", "pk")
        if any(
            a.pk != o.pk and a.debut < o.fin and a.fin > o.debut and (a.lieu_id in occupants[o.lieu_id] or o.lieu_id in occupants[a.lieu_id])
            for o in offices
        )
    ]


def decrire(offices, utilisateur):
    """L'avertissement en clair, ou "" ; un office que cette personne ne voit pas est seulement « occupé »."""
    trouves = genes(offices)
    if not trouves:
        return ""
    montres = trouves[:MONTRES]
    visibles = set(Office.objects.visibles(utilisateur).filter(pk__in=[a.pk for a in montres]))
    textes = [
        f"{localtime(a.debut):%d/%m/%Y %H:%M} – {localtime(a.fin):%H:%M}, {a.lieu} ({a if a in visibles else _('occupé')})" for a in montres
    ]
    if reste := len(trouves) - len(montres):
        textes.append(ngettext("et %d autre", "et %d autres", reste) % reste)
    return _("Ce lieu, ou un lieu lié, est déjà pris au même moment : %s.") % " ; ".join(textes)


def avertir(request, offices):
    """Offices créés, déplacés ou rétablis (voir `complements.CHANGEMENTS`)."""
    if texte := decrire(offices, request.user):
        messages.warning(request, texte)
    return []
