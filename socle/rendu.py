"""Rendu des formulaires (réglage FORM_RENDERER)."""

from django.forms import BoundField, CheckboxInput
from django.forms.renderers import DjangoTemplates


class Champ(BoundField):
    def label_tag(self, contents=None, attrs=None, label_suffix=None, tag=None):
        # La case précède son libellé : « : » n'y annonce rien.
        if isinstance(self.field.widget, CheckboxInput):
            label_suffix = ""
        return super().label_tag(contents, attrs, label_suffix, tag)


class Rendu(DjangoTemplates):
    bound_field_class = Champ
