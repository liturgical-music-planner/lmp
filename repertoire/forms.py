import json
import re
from datetime import date
from functools import reduce
from io import BytesIO
from operator import or_

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db.models import Max, Q
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from PIL import Image, ImageOps

from planning.liturgie import saison
from planning.noms import SAISONS, SANCTORAL, noms_liturgiques, reconnaitre, separer_annee, simple
from socle.forms import ChampLangues, Pastilles, PastilleUnique
from socle.models import Instance

from . import importation
from .devine import devinettes
from .langues import COURANTES, LANGUES, choix
from .models import Chant, Etiquette, Moment, Partition, ProgrammePdf, Recueil, RecueilPersonnalise, Reference, Temps, indispensables, retirer
from .pdf import controler, vignette


class Suggestions(forms.TextInput):
    """Texte complété pendant la frappe. D'autres champs reprennent la même liste par leur attribut `list`."""

    template_name = "repertoire/suggestions.html"

    def __init__(self, nom, valeurs):
        super().__init__({"list": nom})
        self.valeurs = valeurs

    def get_context(self, *args):
        return super().get_context(*args) | {"valeurs": self.valeurs}


class RechercheChant(forms.Widget):
    """Un chant à choisir en tapant titre, paroles ou référence, à la place d'une longue liste (`chants_chercher`)."""

    template_name = "repertoire/recherche_chant.html"
    exclu = None  # pk d'un chant à ne pas proposer

    def get_context(self, name, value, attrs):
        contexte = super().get_context(name, value, attrs)
        choisi = Chant.objects.filter(pk=value).prefetch_related("reference_set__recueil") if str(value or "").isdecimal() else []
        return contexte | {"choisis": choisi, "exclu": self.exclu}


def personnes():
    """Tous les noms déjà donnés à un chant."""
    noms = Chant.objects.order_by().values_list(*Chant.CREDITS)
    return sorted({n for ligne in noms for n in ligne} - {""}, key=simple)


class ChantForm(forms.ModelForm):
    """`bref` : création au passage, sans les textes longs, qui s'ajoutent ensuite sur la fiche."""

    field_order = ["titre", "messe", "couplets", *Chant.CREDITS]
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
        fields = ["titre", "messe", *Chant.CREDITS, "cote", "langue", "moments", "temps", "paroles", "note"]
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
            self.fields["paroles"].help_text = _("Relevées dans le PDF, à relire. Depuis la fiche du chant, « Relever les paroles » recommence.") + " " + _("Mise en forme possible : **gras** et *italique*.")
        attributs = self.fields["auteur"].widget.attrs
        self.fields["auteur"].widget = Suggestions("personnes", personnes())
        self.fields["auteur"].widget.attrs |= attributs
        self.fields["messe"].label = _("Ordinaire de messe")
        self.fields["messe"].help_text = _("Facultatif : pour un Kyrie, un Gloria, un Sanctus…, le nom de l'ordinaire de messe dont il fait partie.")
        attributs = self.fields["messe"].widget.attrs
        messes = Chant.objects.exclude(messe="").order_by("messe").values_list("messe", flat=True).distinct()
        self.fields["messe"].widget = Suggestions("messes", messes)
        self.fields["messe"].widget.attrs |= attributs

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
        return list(Chant.objects.ressemblants(self.cleaned_data["titre"], self.cleaned_data["messe"])[:5])


class ExportForm(forms.Form):
    """Filtres de l'export : au choix dans un même filtre, cumulés d'un filtre à l'autre. Rien : tout, sauf les archivés."""

    q = forms.CharField(label=gettext_lazy("Titre, paroles, auteur, cote, recueil…"), max_length=200, required=False)
    auteur = forms.CharField(label=gettext_lazy("Auteur, compositeur, arrangeur ou harmonisateur"), max_length=200, required=False)
    recueils = forms.ModelMultipleChoiceField(Recueil.objects, label=gettext_lazy("Recueils"), required=False, widget=Pastilles)
    moments = forms.ModelMultipleChoiceField(Moment.objects, label=gettext_lazy("Moments"), required=False, widget=Pastilles)
    temps = forms.ModelMultipleChoiceField(Temps.objects, label=gettext_lazy("Temps liturgiques"), required=False, widget=Pastilles)
    langues = forms.MultipleChoiceField(label=gettext_lazy("Langues"), required=False, widget=Pastilles)
    partitions = forms.ChoiceField(
        label=gettext_lazy("Partitions"),
        choices=[("", gettext_lazy("Avec ou sans")), ("avec", gettext_lazy("Avec partition")), ("sans", gettext_lazy("Sans partition"))],
        required=False,
    )
    archives = forms.ChoiceField(
        label=gettext_lazy("Chants archivés"),
        choices=[("", gettext_lazy("Sans les archivés")), ("avec", gettext_lazy("Avec les archivés")), ("seuls", gettext_lazy("Les archivés seuls"))],
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        utilisees = {n for texte in Chant.objects.values_list("langue", flat=True) for n in texte.split(", ") if n}
        self.fields["langues"].choices = [c for c in choix() if c[0] in utilisees] + [(n, n) for n in sorted(utilisees - set(LANGUES))]
        self.fields["auteur"].widget = Suggestions("personnes", personnes())

    def chants(self):
        """Ceux que retiennent les filtres ; après `is_valid`."""
        d = self.cleaned_data
        chants = Chant.objects.chercher(d["q"].strip()).avec_partition()
        if d["archives"] != "avec":
            chants = chants.filter(archive=d["archives"] == "seuls")
        if d["partitions"]:
            chants = chants.filter(partition_prete=d["partitions"] == "avec")
        if d["auteur"]:
            chants = chants.filter(reduce(or_, (Q(**{f"{champ}__unaccent__icontains": d["auteur"]}) for champ in Chant.CREDITS)))
        if d["recueils"]:
            chants = chants.filter(pk__in=Reference.objects.filter(recueil__in=d["recueils"]).values("chant"))
        for champ in ("moments", "temps"):
            if d[champ]:
                lien = getattr(Chant, champ).through.objects.filter(**{f"{champ}__in": d[champ]})
                chants = chants.filter(pk__in=lien.values("chant"))
        if d["langues"]:  # « Grec » ne doit pas retenir « Grec ancien »
            chants = chants.filter(langue__regex=rf"(^|, )({'|'.join(map(re.escape, d['langues']))})(,|$)")
        return chants


class ImportForm(forms.Form):
    fichier = forms.FileField(
        label=gettext_lazy("Fichier zip de l'export"),
        help_text=gettext_lazy("2 Go au plus. Au-delà, exportez le répertoire en plusieurs fois, avec les filtres."),
        widget=forms.FileInput(attrs={"accept": ".zip,application/zip", "data-max": 2048}),
    )

    def clean_fichier(self):
        fichier = self.cleaned_data["fichier"]
        with importation.ouvrir(fichier) as archive:
            importation.lire(archive)
        fichier.seek(0)
        return fichier


class ChantFusionForm(forms.Form):
    vers = forms.ModelChoiceField(
        Chant.objects,
        label=gettext_lazy("Fiche à garder"),
        widget=RechercheChant,
        help_text=gettext_lazy("Elle reprend tout ce qui dépend de celle-ci. Ses propres informations ne changent pas."),
    )
    confirmer = forms.BooleanField(label=gettext_lazy("Je confirme que c'est le même chant"), label_suffix="")

    def __init__(self, *args, chant, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["vers"].queryset = Chant.objects.exclude(pk=chant.pk)
        self.fields["vers"].widget.exclu = chant.pk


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


class ChampCouverture(forms.FileField):
    """Image réécrite en JPEG, comme les photos d'orgue (`orgues.forms.ChampPhotos`) : rien d'autre que les pixels n'est gardé."""

    TAILLE, COTE = 15, 1000  # Mo, pixels
    widget = forms.FileInput({"accept": "image/jpeg,image/png,image/webp"})

    def clean(self, data, initial=None):
        fichier = super().clean(data, initial)
        return self.reduire(fichier) if data else fichier

    def reduire(self, fichier):
        if fichier.size > self.TAILLE * 1024 * 1024:
            raise ValidationError(_("« %(nom)s » dépasse %(max)d Mo.") % {"nom": fichier.name, "max": self.TAILLE})
        sortie = BytesIO()
        try:
            with Image.open(fichier, formats=["JPEG", "PNG", "WEBP"]) as image:
                image.draft("RGB", (self.COTE, self.COTE))  # JPEG : décodé déjà réduit, bien moins de mémoire
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((self.COTE, self.COTE))
                image.info.clear()
                image.save(sortie, "JPEG", quality=80, optimize=True)
        except Exception:  # Pillow laisse passer des erreurs de toutes sortes sur un fichier abîmé ou piégé
            raise ValidationError(_("« %s » n'est pas une image lisible (JPEG, PNG ou WebP).") % fichier.name)
        return ContentFile(sortie.getvalue(), "couverture.jpg")


class RecueilPdfForm(FichierForm):
    """Remplacement du PDF d'un recueil : à part, car des pages décalées cassent son sommaire."""

    class Meta:
        model = Recueil
        fields = ["fichier"]
        widgets = {"fichier": forms.FileInput(attrs={"accept": "application/pdf"})}

    def clean_fichier(self):
        fichier = super().clean_fichier()
        if "fichier" in self.changed_data and self.instance.pk:
            fin = self.instance.reference_set.aggregate(n=Max("derniere"))["n"] or 0
            if fin > self.instance.pages:
                texte = _("Ce PDF n'a que %(pages)d pages, mais le sommaire va jusqu'à la page %(fin)d.")
                raise ValidationError(texte % {"pages": self.instance.pages, "fin": fin})
        return fichier

    def save(self):
        objet = super().save()
        if self.ancien != objet.fichier.name:
            retirer(objet.fichier.storage, vignette(self.ancien))
        return objet


class RecueilForm(RecueilPdfForm):
    """Un recueil sans PDF peut en recevoir un ici ; ensuite il ne se change que par `RecueilPdfForm`."""

    image = ChampCouverture(
        label=gettext_lazy("Image de couverture"),
        required=False,
        help_text=gettext_lazy("Facultatif : JPEG, PNG ou WebP, 15 Mo au plus. Sans image, la couverture est la première page du PDF, ou à défaut un dessin avec le titre et le sigle."),
    )
    sans_image = forms.BooleanField(label=gettext_lazy("Retirer l'image de couverture actuelle"), label_suffix="", required=False)

    class Meta(RecueilPdfForm.Meta):
        fields = ["nom", "sigle", "categorie", "annexe_de", "fichier", "image"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        attributs = self.fields["categorie"].widget.attrs
        categories = Recueil.objects.exclude(categorie="").order_by("categorie").values_list("categorie", flat=True).distinct()
        self.fields["categorie"].widget = Suggestions("categories", categories)
        self.fields["categorie"].widget.attrs |= attributs
        self.fields["annexe_de"].queryset = Recueil.objects.filter(annexe_de=None).exclude(pk=self.instance.pk)
        self.fields["annexe_de"].empty_label = _("Aucun : c'est un recueil ordinaire")
        if self.ancien:
            del self.fields["fichier"]
        self.ancienne_image = self.instance.image.name
        if not self.ancienne_image:
            del self.fields["sans_image"]

    def save(self):
        if self.cleaned_data.get("sans_image") and "image" not in self.changed_data:
            self.instance.image = ""
        objet = super().save()
        if self.ancienne_image != objet.image.name:
            retirer(objet.image.storage, self.ancienne_image)
        return objet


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


class RecueilPersonnaliseForm(forms.ModelForm):
    class Meta:
        model = RecueilPersonnalise
        fields = ["titre", "sous_titre", "lieu", "date"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}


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
