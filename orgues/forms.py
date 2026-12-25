from datetime import datetime, timedelta
from io import BytesIO

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db.models import Q
from django.forms.utils import from_current_timezone
from django.utils.timezone import localdate, localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from PIL import Image, ImageOps

from planning.forms import champ_date, champ_heure
from planning.models import Exterieur
from socle import donnees
from socle.forms import NomsUrl, PastilleUnique
from socle.models import trier

from .models import Entretien, Facteur, Orgue, Photo, Reservation, Signalement, Usage

POUR_AUTRUI = ["personne", "exterieur", "groupe", "contact", "email"]  # les trois premiers s'excluent


class ReservationForm(forms.ModelForm):
    """Pour soi ; qui gère les orgues peut aussi réserver pour quelqu'un d'autre."""

    date = champ_date(gettext_lazy("Date"))
    de = champ_heure(gettext_lazy("De"))
    a = champ_heure(gettext_lazy("À"))

    class Meta:
        model = Reservation
        fields = ["orgue", "date", "de", "a", "nature", "motif", "note", *POUR_AUTRUI]
        widgets = {"nature": PastilleUnique}

    def __init__(self, *args, demandeur, gere, **kwargs):
        super().__init__(*args, **kwargs)
        self.demandeur = demandeur
        if self.instance.pk:
            debut, fin = localtime(self.instance.debut), localtime(self.instance.fin)
            self.initial |= {"date": debut.date(), "de": debut.time(), "a": fin.time()}
        self.fields["orgue"].queryset = Orgue.objects.filter(archive=False).select_related("lieu")
        if not gere:
            for nom in POUR_AUTRUI:
                del self.fields[nom]
            return
        for nom in ("personne", "exterieur"):
            champ = self.fields[nom]
            if nom == "personne":
                champ.queryset = champ.queryset.filter(Q(is_active=True) | Q(pk=self.instance.personne_id))
                champ.help_text = gettext_lazy("Pour vous-même, laissez vides ce champ et les suivants.")
            else:
                champ.queryset = Exterieur.presents() | Exterieur.objects.filter(pk=self.instance.exterieur_id)
            champ.choices = [("", "–"), *((p.pk, str(p)) for p in trier(champ.queryset))]

    def clean(self):
        d = super().clean()
        if self.errors:
            return d
        r = self.instance
        r.debut, r.fin = (from_current_timezone(datetime.combine(d["date"], d[h].replace(second=0, microsecond=0))) for h in ("de", "a"))
        if r.debut < now():
            raise ValidationError(_("Ce créneau est déjà passé."))
        choisis = [d[nom] for nom in POUR_AUTRUI[:3] if d.get(nom)]
        if len(choisis) > 1:
            raise ValidationError(_("Choisissez une seule personne : un utilisateur, un extérieur, ou un nom à taper."))
        if not choisis:
            d["personne"] = r.personne = self.demandeur
        if d["nature"] != Reservation.Nature.AUTRE:
            d["motif"] = ""
        return d


class DemandePubliqueForm(ReservationForm):
    """Remplie par un inconnu : il ne peut désigner ni un compte ni un extérieur, seulement se nommer."""

    JOURS = 730  # au plus loin : au-delà, une erreur de saisie ou un abus
    AUTRE = "autre"  # n'est le numéro d'aucune utilisation

    pour = forms.ChoiceField(label=gettext_lazy("Pour"), widget=PastilleUnique)

    class Meta(ReservationForm.Meta):
        fields = ["orgue", "date", "de", "a", "pour", "motif", "groupe", "email", "contact", "note"]
        labels = {
            "groupe": gettext_lazy("Votre nom ou celui de votre groupe"),
            "contact": gettext_lazy("Téléphone"),
            "motif": gettext_lazy("Précision"),
        }
        help_texts = {
            "email": gettext_lazy("Pour vous répondre. Visible par la gestion des orgues seulement."),
            "contact": gettext_lazy("Facultatif. Visible par la gestion des orgues seulement."),
            "motif": gettext_lazy("Obligatoire pour « Autre »."),
            "note": gettext_lazy("Facultatif. Ex. : nom de l'organiste, nombre de personnes."),
        }

    def __init__(self, *args, **kwargs):
        forms.ModelForm.__init__(self, *args, **kwargs)
        self.demandeur = None
        donnees.ajouter_accord(self)
        self.fields["orgue"].queryset = Orgue.objects.filter(archive=False).select_related("lieu")
        self.usages = {str(u.pk): u.nom for u in Usage.objects.all()}
        self.fields["pour"].choices = [*self.usages.items(), (self.AUTRE, _("Autre"))]
        self.fields["pour"].initial = next(iter(self.usages), self.AUTRE)
        for nom in ("groupe", "email"):
            self.fields[nom].required = True

    def clean_date(self):
        if self.cleaned_data["date"] > localdate() + timedelta(days=self.JOURS):
            raise ValidationError(_("Cette date est trop lointaine : deux ans à l'avance au plus."))
        return self.cleaned_data["date"]

    def clean(self):
        d = self.cleaned_data
        pour = d.get("pour")
        if pour == self.AUTRE:
            d["nature"] = Reservation.Nature.AUTRE
            if not d.get("motif"):
                self.add_error("motif", _("Précisez l'utilisation."))
        elif pour:
            # Le nom est recopié : supprimer l'utilisation plus tard ne change pas la demande.
            nom = self.usages[pour]
            d["nature"] = next((n for n, libelle in Reservation.Nature.choices if str(libelle) == nom), Reservation.Nature.AUTRE)
            d["motif"] = nom
        self.instance.nature = d.get("nature", self.instance.nature)
        dater_accord(self)
        return super().clean()


class EffacerDemandeurForm(forms.Form):
    reservations = forms.ModelMultipleChoiceField(
        None,
        label=gettext_lazy("Réservations à effacer"),
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": gettext_lazy("Cochez au moins une réservation.")},
    )

    def __init__(self, *args, siennes, **kwargs):
        super().__init__(*args, **kwargs)
        champ = self.fields["reservations"]
        champ.queryset = champ.initial = siennes.select_related("orgue__lieu", "personne", "exterieur")
        champ.label_from_instance = lambda r: f"{r.titulaire} · {r}"


class PlusieursFichiers(forms.FileInput):
    allow_multiple_selected = True


class ChampPhotos(forms.FileField):
    """Plusieurs photos, chacune réécrite en JPEG : rien d'autre que l'image n'est gardé."""

    MAX, TAILLE, COTE = 5, 15, 2000  # photos, Mo, pixels
    widget = PlusieursFichiers({"accept": "image/jpeg,image/png,image/webp"})

    def clean(self, fichiers, initial=None):
        fichiers = fichiers or []
        if len(fichiers) > self.MAX:
            raise ValidationError(_("%d photos au plus.") % self.MAX)
        return [self.reduire(f) for f in fichiers]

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
            raise ValidationError(_("« %s » n'est pas une photo lisible (JPEG, PNG ou WebP).") % fichier.name)
        return ContentFile(sortie.getvalue(), "photo.jpg")


class SignalementForm(NomsUrl, forms.ModelForm):
    noms_url = {"orgue": "organ"}

    photos = ChampPhotos(
        label=gettext_lazy("Photos"),
        required=False,
        help_text=gettext_lazy("Facultatif, 5 au plus. Elles sont réduites, et le lieu de prise de vue est effacé."),
    )

    class Meta:
        model = Signalement
        fields = ["orgue", "genre", "texte"]
        widgets = {"genre": PastilleUnique}

    def __init__(self, *args, adresse, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["orgue"].queryset = Orgue.objects.filter(archive=False).select_related("lieu")
        # Les claviers et les jeux proposés sont ceux de l'orgue choisi.
        partie = {"hx-target": "#precisions", "hx-select": "#precisions", "hx-swap": "outerHTML"}
        self.fields["orgue"].widget.attrs |= {"hx-get": adresse, "hx-trigger": "change"} | partie

    def save(self):
        objet = super().save()
        for image in self.cleaned_data["photos"]:
            Photo.objects.create(signalement=objet, image=image)
        return objet


def initiales(titulaire):
    """« G. P. » : de quoi se reconnaître sans révéler le nom à qui ne l'a pas vu."""
    return " ".join(f"{mot[0].upper()}." for mot in str(titulaire).replace("-", " ").split()[:4])


def dater_accord(form):
    if form.cleaned_data.get("accord"):
        form.instance.accord_le = now()


class SignalementPublicForm(forms.ModelForm):
    """Envoyé par une personne sans compte, depuis l'affiche de l'orgue : ni photo, ni choix d'orgue (celui de la page)."""

    reservation = forms.ChoiceField(
        label=gettext_lazy("Êtes-vous la réservation… ?"), required=False, widget=PastilleUnique, help_text=gettext_lazy("Facultatif.")
    )

    class Meta:
        model = Signalement
        fields = ["genre", "texte", "nom"]
        widgets = {"genre": PastilleUnique}

    def __init__(self, *args, propositions, **kwargs):
        super().__init__(*args, **kwargs)
        self.propositions = {str(r.pk): r for r in propositions}
        donnees.ajouter_accord(self)
        if not propositions:
            del self.fields["reservation"]
            return
        heure = lambda d: localtime(d).strftime("%H h %M")  # noqa: E731
        choix = [(str(r.pk), _("de %(debut)s à %(fin)s (%(qui)s)") % {"debut": heure(r.debut), "fin": heure(r.fin), "qui": initiales(r.titulaire)}) for r in propositions]
        self.fields["reservation"].choices = [*choix, ("", _("Non, quelqu'un d'autre"))]

    def clean(self):
        d = super().clean()
        choisie = self.data.get("reservation", "")  # même sans la question : une valeur forgée est refusée
        if choisie and choisie not in self.propositions:
            raise ValidationError(_("Cette réservation n'est pas proposée."))
        self.instance.reservation = self.propositions.get(choisie)
        dater_accord(self)
        return d


class ChampSuggere(forms.TextInput):
    """Zone de texte libre qui propose, en tapant, ce qui a déjà été écrit."""

    template_name = "orgues/suggere.html"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.suggestions = []

    def get_context(self, name, value, attrs):
        contexte = super().get_context(name, value, attrs)
        if contexte["widget"]["attrs"].get("id"):
            contexte["widget"]["attrs"]["list"] = contexte["widget"]["attrs"]["id"] + "_liste"
        contexte["widget"]["suggestions"] = self.suggestions
        return contexte


class OrgueForm(forms.ModelForm):
    """Le facteur se choisit parmi ceux de l'annuaire (ou celui déjà noté sur la fiche), ou se crée d'un mot."""

    nouveau_facteur = forms.CharField(label=gettext_lazy("Ou un nouveau facteur"), max_length=200, required=False)
    field_order = ["nom", "lieu", "facteur", "nouveau_facteur"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        noms = list(Facteur.objects.values_list("nom", flat=True))
        if self.instance.facteur and self.instance.facteur not in noms:  # repris de l'Inventaire, pas dans l'annuaire
            noms.append(self.instance.facteur)
        self.fields["facteur"] = forms.ChoiceField(label=self.fields["facteur"].label, required=False, choices=[("", "–"), *((n, n) for n in noms)])

    def clean(self):
        d = super().clean()
        if d.get("facteur") and d.get("nouveau_facteur"):
            self.add_error("nouveau_facteur", _("Choisissez un facteur de la liste, ou saisissez-en un nouveau, pas les deux."))
        return d

    def save(self, commit=True):
        nom = self.cleaned_data.get("nouveau_facteur", "").strip()
        if nom:
            existant = Facteur.objects.filter(nom__iexact=nom).first() or Facteur.objects.create(nom=nom)
            self.instance.facteur = existant.nom
        return super().save(commit)


class EntretienForm(forms.ModelForm):
    """Passé ou prévu selon sa date. Le facteur se choisit dans les fiches, ou se crée ici d'un mot."""

    nouveau_facteur = forms.CharField(
        label=gettext_lazy("Ou un nouveau facteur"), max_length=200, required=False, help_text=gettext_lazy("Sa fiche est créée ; ses coordonnées se complètent ensuite.")
    )
    field_order = ["date", "date_fin", "objet", "facteur", "nouveau_facteur", "texte", "prochaine"]

    class Meta:
        model = Entretien
        fields = ["date", "date_fin", "objet", "facteur", "texte", "prochaine"]
        widgets = {
            "date": forms.DateInput({"type": "date"}, format="%Y-%m-%d"),
            "date_fin": forms.DateInput({"type": "date"}, format="%Y-%m-%d"),
            "prochaine": forms.DateInput({"type": "date"}, format="%Y-%m-%d"),
            "objet": ChampSuggere,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["objet"].widget.suggestions = list(Entretien.objects.order_by("objet").values_list("objet", flat=True).distinct()[:200])

    def clean(self):
        d = super().clean()
        if d.get("date_fin") and d.get("date") and d["date_fin"] < d["date"]:
            self.add_error("date_fin", _("La fin ne peut pas précéder le début."))
        if d.get("facteur") and d.get("nouveau_facteur"):
            self.add_error("nouveau_facteur", _("Choisissez un facteur de la liste, ou saisissez-en un nouveau, pas les deux."))
        return d

    def save(self, commit=True):
        nom = self.cleaned_data.get("nouveau_facteur", "").strip()
        if nom:
            self.instance.facteur = Facteur.objects.filter(nom__iexact=nom).first() or Facteur.objects.create(nom=nom)
        return super().save(commit)
