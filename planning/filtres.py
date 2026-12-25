"""Barre de filtres des écrans qui portent sur les offices à venir, appliquée sans bouton (`_filtres.html`)."""

from datetime import date, timedelta

from django import forms
from django.utils.timezone import localdate
from django.utils.translation import gettext_lazy

from .forms import AttributionForm
from .liturgie import genres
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
        if "month" in donnees and "from" not in parametres:
            try:
                premier = date.fromisoformat(donnees["month"] + "-01")
                dernier = (premier + timedelta(days=31)).replace(day=1) - timedelta(days=1)
                donnees |= {"from": premier.isoformat(), "to": dernier.isoformat()}
            except (ValueError, OverflowError):
                pass  # mois illisible : la période par défaut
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
        return [o for o, (nature, _saison) in zip(offices, genres(offices)) if nature != "semaine"]
