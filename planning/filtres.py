"""Barre de filtres des écrans qui portent sur les offices à venir, appliquée sans bouton (`_filtres.html`)."""

from datetime import timedelta

from django import forms
from django.utils.timezone import localdate
from django.utils.translation import gettext_lazy

from .forms import AttributionForm
from .liturgie import ANTICIPEE, calendrier, nature
from .models import Office, TypeOffice
from .views import onglets


class FiltreOffices(AttributionForm):
    """Période, type ou groupe d'office, jours, et « masquer les offices complets » (actif tant que `hide=0` n'est pas envoyé)."""

    noms_url = {"du": "from", "au": "to", "offices": "services", "jours": "days"}
    offices = forms.ChoiceField(label=gettext_lazy("Offices"), required=False)
    jours = forms.ChoiceField(
        label=gettext_lazy("Jours"), required=False, choices=[("", gettext_lazy("Tous")), ("feast", gettext_lazy("Dimanches et fêtes"))]
    )

    def __init__(self, parametres):
        """Sans période demandée, ou passée : les quatre semaines à venir. Jamais avant aujourd'hui."""
        aujourdhui = localdate()
        defaut = {"from": aujourdhui.isoformat(), "to": (aujourdhui + timedelta(days=27)).isoformat()}
        donnees = defaut | parametres.dict()
        if "" < donnees["to"] < defaut["from"]:
            donnees |= defaut
        elif "" < donnees["from"] < defaut["from"]:
            donnees["from"] = defaut["from"]
        super().__init__(donnees)
        types = TypeOffice.objects.filter(pk__in=Office.objects.values("type")).select_related("groupe").order_by("nom")
        groupes = {f"group={t.groupe_id}": t.groupe.nom for t in types if t.groupe}
        self.fields["offices"].choices = [("", gettext_lazy("Tous")), *groupes.items(), *((f"type={t.pk}", t.au_pluriel) for t in types)]
        self.masquer = donnees.get("hide", "1") == "1"

    def type_ou_groupe(self):
        """Le filtre à poser sur la requête des offices."""
        nom, _egal, valeur = self.cleaned_data["offices"].partition("=")
        return onglets({nom: valeur})[1] if nom else {}

    def selon_les_jours(self, offices):
        """Les offices du genre de jour demandé ; une messe anticipée compte pour son lendemain."""
        if not offices or not self.cleaned_data["jours"]:
            return offices
        jours = calendrier(self.cleaned_data["du"], self.cleaned_data["au"] + timedelta(days=1))

        def celebre(o):
            jour = localdate(o.debut)
            veille = o.celebration in (ANTICIPEE, "veillee") or o.celebration == "nuit" and jour.day == 24
            return jours[jour + timedelta(days=1) if veille else jour]

        return [o for o in offices if nature(celebre(o)) != "semaine"]
