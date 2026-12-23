"""Échéances d'entretien."""

from django.urls import reverse
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from socle.droits import titulaires
from socle.langues import plus_tard
from socle.models import Notification

from .models import Entretien


def rappeler(instance, dates):
    """Avis du jour (voir `planning.complements`) : les échéances qui entrent dans le délai."""
    if not instance.delai_entretien:
        return []
    proches = Entretien.objects.filter(prochaine__range=dates(instance.delai_entretien), orgue__archive=False)
    proches = list(proches.select_related("orgue__lieu"))
    gestion = titulaires("orgues.gerer_orgues") if proches else []
    return [
        Notification(
            destinataire=p,
            genre=Notification.Genre.ORGUES,
            importante=True,
            texte=plus_tard(lambda e=e: _("Entretien à prévoir avant le %(date)s : %(orgue)s (%(objet)s)")
            % {"date": date_format(e.prochaine, "j F Y"), "orgue": e.orgue, "objet": e.objet}),
            lien=reverse("orgue", args=[e.orgue_id]),
        )
        for e in proches
        for p in gestion
    ]
