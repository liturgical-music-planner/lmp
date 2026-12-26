"""Barre de filtres des écrans qui portent sur les offices à venir, appliquée sans bouton (`_filtres.html`)."""

from datetime import date, timedelta

from django import forms
from django.utils.timezone import localdate
from django.utils.translation import gettext_lazy

from .forms import AttributionForm, PublicationForm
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

    def __init__(self, parametres, duree=28):
        """Sans période demandée, ou passée : les `duree` jours à venir (quatre semaines). Jamais avant aujourd'hui."""
        aujourdhui = localdate()
        defaut = {"from": aujourdhui.isoformat(), "to": (aujourdhui + timedelta(days=duree - 1)).isoformat()}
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
        self.fields["offices"].choices = choix_offices(Office.objects.all())
        self.masquer = donnees.get("hide", "1") == "1"

    def type_ou_groupe(self):
        """Le filtre à poser sur la requête des offices."""
        return filtre_offices(self.cleaned_data["offices"])

    def selon_les_jours(self, offices):
        """Les offices du genre de jour demandé ; une messe anticipée compte pour son lendemain."""
        if not offices or not self.cleaned_data["jours"]:
            return offices
        return dimanches_et_fetes(offices)


def choix_offices(offices):
    """Les groupes puis les types de ces offices, pour un choix « type ou groupe »."""
    types = TypeOffice.objects.filter(pk__in=offices.values("type")).select_related("groupe").order_by("nom")
    groupes = {f"group={t.groupe_id}": t.groupe.nom for t in types if t.groupe}
    return [("", gettext_lazy("Tous")), *groupes.items(), *((f"type={t.pk}", t.au_pluriel) for t in types)]


def filtre_offices(choix):
    nom, _egal, valeur = choix.partition("=")
    return onglets({nom: valeur})[1] if nom else {}


def dimanches_et_fetes(offices):
    return [o for o, (nature, _saison) in zip(offices, genres(offices)) if nature != "semaine"]


class ProgrammesForm(PublicationForm):
    """Export PDF des programmes : contrairement à `FiltreOffices`, le passé reste imprimable."""

    noms_url = {"du": "from", "au": "to", "offices": "services", "feast": "feast", "mine": "mine"}
    offices = forms.ChoiceField(label=gettext_lazy("Offices"), required=False)
    feast = forms.BooleanField(label=gettext_lazy("Dimanches et fêtes seulement"), required=False)
    mine = forms.BooleanField(label=gettext_lazy("Seulement ceux qui me concernent"), required=False)

    def __init__(self, personne, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["offices"].choices = choix_offices(Office.objects.visibles(personne))
