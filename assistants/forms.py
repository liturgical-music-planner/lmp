from datetime import timedelta

from django import forms
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

from socle.models import Instance
from socle.vues_double_auth import MotDePasseForm

from .models import Jeton


class ExperimentalForm(forms.ModelForm):
    class Meta:
        model = Instance
        fields = ["mcp", "mcp_ecriture"]


class JetonForm(MotDePasseForm, forms.ModelForm):
    duree = forms.TypedChoiceField(
        label=_("durée"), coerce=int, initial=90,
        choices=[(7, _("7 jours")), (30, _("30 jours")), (90, _("90 jours")), (365, _("1 an"))],
    )

    class Meta:
        model = Jeton
        fields = ["nom", "ecriture"]

    field_order = ["nom", "duree", "ecriture", "mot_de_passe"]

    def clean(self):
        donnees = super().clean()
        if "duree" in donnees:
            self.instance.expire_le = now() + timedelta(days=donnees["duree"])
        self.instance.compte = self.compte
        return donnees
