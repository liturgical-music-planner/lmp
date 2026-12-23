from django import forms

from socle.models import Instance


class ExperimentalForm(forms.ModelForm):
    class Meta:
        model = Instance
        fields = ["mcp", "mcp_ecriture"]
