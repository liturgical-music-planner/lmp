import json
from datetime import date

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Max
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from planning.liturgie import saison
from planning.noms import SAISONS, SANCTORAL, noms_liturgiques, reconnaitre, separer_annee, simple
from socle.forms import ChampLangues, Pastilles, PastilleUnique
from socle.models import Instance

from .devine import devinettes
from .langues import COURANTES, LANGUES, choix
from .models import Chant, Etiquette, Moment, Partition, ProgrammePdf, Recueil, Reference, indispensables, retirer
from .pdf import controler


class Suggestions(forms.TextInput):
    """Texte complété pendant la frappe. D'autres champs reprennent la même liste par leur attribut `list`."""

    template_name = "repertoire/suggestions.html"

    def __init__(self, nom, valeurs):
        super().__init__({"list": nom})
        self.valeurs = valeurs

    def get_context(self, *args):
        return super().get_context(*args) | {"valeurs": self.valeurs}


def personnes():
    """Tous les noms déjà donnés à un chant."""
    noms = Chant.objects.order_by().values_list(*Chant.CREDITS)
    return sorted({n for ligne in noms for n in ligne} - {""}, key=simple)


class ChantForm(forms.ModelForm):
    """`bref` : création au passage, sans les textes longs, qui s'ajoutent ensuite sur la fiche."""

    field_order = ["titre", "couplets", *Chant.CREDITS]
    # Coché, il montre le champ des couplets et renomme l'autre (`style.css`) ; décoché, il le vide.
    couplets = forms.MultipleChoiceField(
        label=gettext_lazy("Couplets différents du refrain pour"),
        choices=[
            ("auteur", gettext_lazy("Le texte")),
            ("compositeur", gettext_lazy("La musique")),
            ("arrangeur", gettext_lazy("L'arrangement")),
            ("harmonisateur", gettext_lazy("L'harmonisation")),
        ],
        required=False,
        widget=Pastilles,
    )

    langue = ChampLangues([(n, n) for n in LANGUES], separateur=", ", principales=len(COURANTES))

    class Meta:
        model = Chant
        fields = ["titre", *Chant.CREDITS, "cote", "langue", "moments", "temps", "paroles", "note"]
        widgets = {
            **{champ: forms.TextInput({"list": "personnes"}) for champ in Chant.CREDITS[1:]},
            "moments": Pastilles,
            "temps": Pastilles,
        }

    def __init__(self, *args, bref=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["couplets"] = [c for c, _nom in self.fields["couplets"].choices if getattr(self.instance, f"{c}_couplets")]
        for role, (tout, refrain, _couplets) in Chant.ROLES.items():
            self.fields[role].label = format_html('<span class="tout">{}</span><span class="refrain">{}</span>', tout, refrain)
        ancien = self.fields["langue"].prepare_value(self.initial.get("langue", ""))  # une langue d'une ancienne fiche reste
        self.fields["langue"].choices = [*choix(), *((n, n) for n in ancien if n not in LANGUES)]
        if not self.instance.pk:  # à la création seulement ; `socle.js` pré-coche, la personne corrige
            self.fields["titre"].widget.attrs["data-devine"] = json.dumps(devinettes(Moment.objects.all()))
        if bref:
            del self.fields["paroles"], self.fields["note"]
        if not bref:
            self.fields["paroles"].help_text = _("Relevées dans le PDF, à relire. Depuis la fiche du chant, « Relever les paroles » recommence.")
        attributs = self.fields["auteur"].widget.attrs
        self.fields["auteur"].widget = Suggestions("personnes", personnes())
        self.fields["auteur"].widget.attrs |= attributs

    def save(self, commit=True):
        if "paroles" in self.changed_data:
            self.instance.paroles_relevees = False
        return super().save(commit)

    def clean(self):
        donnees = super().clean()
        for champ, _nom in self.fields["couplets"].choices:
            if champ not in donnees.get("couplets", []):
                donnees[f"{champ}_couplets"] = ""
        return donnees

    def ressemblants(self):
        """Fiches au titre proche, à signaler avant d'en créer une nouvelle."""
        return list(Chant.objects.ressemblants(self.cleaned_data["titre"])[:5])


class ChantFusionForm(forms.Form):
    vers = forms.ModelChoiceField(
        Chant.objects,
        label=gettext_lazy("Fiche à garder"),
        help_text=gettext_lazy("Elle reprend tout ce qui dépend de celle-ci. Ses propres informations ne changent pas."),
    )
    confirmer = forms.BooleanField(label=gettext_lazy("Je confirme que c'est le même chant"), label_suffix="")

    def __init__(self, *args, chant, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["vers"].queryset = Chant.objects.exclude(pk=chant.pk).prefetch_related("reference_set__recueil")
        self.fields["vers"].label_from_instance = lambda c: f"{c.nom_complet} – {c.signature}" if c.signature else c.nom_complet


class FichierForm(forms.ModelForm):
    """Contrôle le PDF envoyé, et efface celui qu'il remplace."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ancien = self.instance.fichier.name
        self.fields["fichier"].widget.attrs["data-max"] = Instance.objects.get().taille_pdf  # refusé avant l'envoi

    def clean_fichier(self):
        fichier = self.cleaned_data["fichier"]
        if "fichier" in self.changed_data:
            self.instance.pages = controler(fichier)
        return fichier

    def save(self):
        objet = super().save()
        if self.ancien and self.ancien != objet.fichier.name:
            retirer(objet.fichier.storage, self.ancien)
        return objet


class PartitionForm(FichierForm):
    class Meta:
        model = Partition
        fields = ["fichier", "libelle", "fonctions", "note"]
        widgets = {"fichier": forms.FileInput(attrs={"accept": "application/pdf"}), "fonctions": Pastilles}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.reference:
            del self.fields["fichier"]  # ses pages se choisissent dans le sommaire du recueil
        if self.instance.etat != Partition.Etat.PUBLIEE:
            del self.fields["fonctions"]  # une partition personnelle ne sert qu'à son propriétaire


class ProgrammePdfForm(FichierForm):
    class Meta:
        model = ProgrammePdf
        fields = ["fichier"]
        widgets = {"fichier": forms.FileInput(attrs={"accept": "application/pdf"})}


class RecueilForm(FichierForm):
    class Meta:
        model = Recueil
        fields = ["nom", "sigle", "fichier"]
        widgets = {"fichier": forms.FileInput(attrs={"accept": "application/pdf"})}

    def clean_fichier(self):
        fichier = super().clean_fichier()
        if "fichier" in self.changed_data and self.instance.pk:
            fin = self.instance.reference_set.aggregate(n=Max("derniere"))["n"] or 0
            if fin > self.instance.pages:
                texte = _("Ce PDF n'a que %(pages)d pages, mais le sommaire va jusqu'à la page %(fin)d.")
                raise ValidationError(texte % {"pages": self.instance.pages, "fin": fin})
        return fichier


def saison_de(celebration, noms):
    """Temps liturgique d'une célébration reconnue dans le calendrier (`noms_liturgiques`) ; None si inconnue."""
    place = noms.get(separer_annee(celebration)[0])
    if place is None:
        return None
    temps, n = place
    if temps < SANCTORAL:
        return SAISONS[temps]
    mois, jour = divmod(n - 1, 31)  # fête à date fixe : n = mois * 31 + jour
    return saison(date(2027, mois, jour + 1))


class ReferenceForm(forms.ModelForm):
    """Numéro, référence ou célébration : un champ par `nature`, de même nom, à l'écran ; un seul en base (`numero`)."""

    template_name_div = "repertoire/reference.html"
    numero = forms.IntegerField(label=gettext_lazy("Numéro"), min_value=1, max_value=99999, required=False)  # selon la nature, voir `clean`
    reference = forms.CharField(
        label=gettext_lazy("Référence"), max_length=200, required=False, help_text=gettext_lazy("Ex. : 10 bis, A 12-3.")
    )
    celebration = forms.CharField(
        label=gettext_lazy("Célébration"),
        max_length=200,
        required=False,
        help_text=gettext_lazy("Ex. : 3e dimanche du temps ordinaire, année B."),
    )

    class Meta:
        model = Reference
        fields = ["nature", "numero", "premiere", "derniere"]
        widgets = {"nature": PastilleUnique}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        r = self.instance
        if not r.pk and (derniere := r.recueil.reference_set.order_by("-pk").first()):
            self.initial["nature"] = derniere.nature  # un psautier se remplit d'un bout à l'autre par célébrations
        self.initial |= {"numero": ""} | {r.nature: r.numero}
        self.noms = noms_liturgiques()
        self.fields["celebration"].widget = Suggestions("celebrations", self.noms)
        self.fields["celebration"].widget.attrs["maxlength"] = 200
        if not r.recueil.fichier:
            del self.fields["premiere"], self.fields["derniere"]
            return
        for nom in ("premiere", "derniere"):  # l'étiquette visible est commune aux deux
            self.fields[nom].widget.attrs["aria-label"] = self.fields[nom].label
            self.fields[nom].help_text = ""

    def clean(self):
        donnees, r = super().clean(), self.instance
        champ = donnees.get("nature") or "numero"
        texte = " ".join(str(donnees.get(champ) or "").split())
        if champ == "celebration":
            texte = reconnaitre(texte, self.noms) or texte
        if not texte and champ not in self.errors:
            self.add_error(champ, _("Ce champ est obligatoire."))
        donnees["numero"] = texte
        if r.pk and r.recueil.fichier and "premiere" not in self.errors and not donnees.get("premiere"):
            if indispensables(Partition.objects.filter(reference=r)):
                self.add_error("premiere", _("Ces pages ont servi à un office passé : changez-les, mais gardez-en."))
        # Django ne vérifie pas une contrainte dont le recueil et le chant sont absents du formulaire.
        memes = Reference.objects.filter(recueil=r.recueil_id, chant=r.chant_id, numero=texte)
        if texte and r.chant_id and memes.exclude(pk=r.pk).exists():
            doublons = {
                "numero": _("Ce chant a déjà ce numéro dans ce recueil."),
                "reference": _("Ce chant a déjà cette référence dans ce recueil."),
                "celebration": _("Ce chant y est déjà pour cette célébration."),
            }
            self.add_error(champ, doublons[champ])
        return donnees


class MomentForm(forms.ModelForm):
    """Étiquettes déjà connues à cocher ; les nouvelles se créent en les saisissant, séparées par une virgule."""

    nouvelles = forms.CharField(label=gettext_lazy("Nouvelles étiquettes"), required=False, help_text=gettext_lazy("Séparées par une virgule."))

    class Meta:
        model = Moment
        fields = ["nom", "etiquettes", "partage"]
        widgets = {"etiquettes": Pastilles}

    def clean_partage(self):
        partage = self.cleaned_data["partage"]
        if partage and (partage.partage_id or partage == self.instance or self.instance.pk and Moment.objects.filter(partage=self.instance).exists()):
            raise ValidationError(_("Choisissez un autre moment, qui ne reprend pas lui-même une partition. Un moment déjà repris par un autre ne peut pas en reprendre un."))
        return partage

    def clean_nouvelles(self):
        noms = {n.strip() for n in self.cleaned_data["nouvelles"].split(",") if n.strip()}
        if any(len(n) > Etiquette._meta.get_field("nom").max_length for n in noms):
            raise ValidationError(_("Une étiquette ne dépasse pas 50 caractères."))
        return sorted(noms)

    def save(self, commit=True):
        moment = super().save(commit)
        if commit:
            for nom in self.cleaned_data["nouvelles"]:
                moment.etiquettes.add(Etiquette.objects.filter(nom__iexact=nom).first() or Etiquette.objects.create(nom=nom))
            Etiquette.objects.filter(moment=None).delete()  # une étiquette sans moment ne sert plus
        return moment
