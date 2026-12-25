from datetime import date, datetime, time, timedelta
from uuid import uuid4

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.forms.utils import from_current_timezone
from django.utils.timezone import localdate, localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from socle.forms import ChampLangues as ChampLanguesSocle
from socle.forms import NomsUrl, PastilleUnique, Pastilles
from socle.models import Instance, Utilisateur, trier

from .langues import plusieurs_langues
from .liturgie import ANTICIPEE, anticipee_par_defaut, calendrier, genres, paques
from .models import DUREE, LANGUES, Absence, AvisEnAttente, BesoinType, Candidature, Exterieur, Fonction, Habitude, Office, Poste, TypeOffice, cle, competents

JOUR_MIN, JOUR_MAX = date(1900, 1, 1), date(2200, 12, 31)


def rang(jour):
    return (jour.day - 1) // 7


PERSONNALISEE = "personnalisee"
MENSUELLE = "mois"
UNITES = [("jour", gettext_lazy("jours")), ("semaine", gettext_lazy("semaines")), ("mois", gettext_lazy("mois"))]


def regle_personnalisee(debut, jour, n, unite, jours, mensuel):
    """Le jour fait-il partie d'une série « tous les n jours, semaines ou mois » qui commence le jour `debut` ?"""
    if jour < debut:
        return False
    if unite == "jour":
        return (jour - debut).days % n == 0
    if unite == "semaine":
        semaines = ((jour - timedelta(days=jour.weekday())) - (debut - timedelta(days=debut.weekday()))).days // 7
        return semaines % n == 0 and jour.weekday() in (jours or {debut.weekday()})
    if ((jour.year - debut.year) * 12 + jour.month - debut.month) % n:
        return False
    if mensuel == "date":
        return jour.day == debut.day
    if jour.weekday() != debut.weekday():
        return False
    if mensuel == "dernier":
        return (jour + timedelta(days=7)).month != jour.month
    return rang(jour) == rang(debut)


# Pour chaque répétition : le jour `j` fait-il partie de la série qui commence le jour `d` ?
REPETITIONS = {
    "jour": (gettext_lazy("Tous les jours"), lambda d, j: True),
    "sauf_dimanche": (gettext_lazy("Du lundi au samedi"), lambda d, j: j.weekday() != 6),
    "semaine": (gettext_lazy("Chaque semaine, le même jour"), lambda d, j: (j - d).days % 7 == 0),
    "quinzaine": (gettext_lazy("Une semaine sur deux, le même jour"), lambda d, j: (j - d).days % 14 == 0),
    "rang": (
        gettext_lazy("Chaque mois, au même rang (ex. 1er dimanche)"),
        lambda d, j: j.weekday() == d.weekday() and rang(j) == rang(d),
    ),
    "dernier": (
        gettext_lazy("Chaque mois, le dernier (ex. dernier dimanche)"),
        lambda d, j: j.weekday() == d.weekday() and (j + timedelta(days=7)).month != j.month,
    ),
}


def champ_date(label, **options):
    return forms.DateField(
        label=label,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        validators=[MinValueValidator(JOUR_MIN), MaxValueValidator(JOUR_MAX)],
        **options,
    )


def champ_heure(label, **options):
    return forms.TimeField(
        label=label, widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"), **options
    )


class BesoinsForm(forms.ModelForm):
    """Ajoute un nombre de personnes par fonction."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not plusieurs_langues():  # celles déjà notées restent en base
            del self.fields["langues"]
        actuels = self.instance.besoins() if self.instance.pk else {}
        self.fonctions = {f"besoin_{f.pk}": f for f in Fonction.objects.all()}
        for nom, fonction in self.fonctions.items():
            self.fields[nom] = forms.IntegerField(
                label=fonction.nom, min_value=0, max_value=50, initial=actuels.get(fonction, 0)
            )

    def principaux(self):
        return [c for c in self.visible_fields() if c.name not in self.fonctions and c.name != "suivants"]

    def equipe(self):
        return [self[nom] for nom in self.fonctions]

    def besoins_changes(self):
        return {f: self.cleaned_data[nom] for nom, f in self.fonctions.items() if nom in self.changed_data}


class ChampLangues(ChampLanguesSocle):
    def __init__(self, **options):
        super().__init__(LANGUES.items(), principales=6, **options)


def si_vide(valeur=None):
    """Le même texte sous chaque champ qui, laissé vide, reprend celui du type."""
    return _("Si vide : celui du type") if valeur is None else _("Si vide : celui du type (%s)") % valeur


def heritage(t):
    """{champ d'un office: texte d'aide} pour ce type."""
    besoins = {f"besoin_{b.fonction_id}": b.en_clair() for b in t.besointype_set.all()}
    return {
        "titre": si_vide(t),
        "duree": si_vide(t.duree),
        "lieu": si_vide(t.lieu or _("aucun")),
    } | {f"besoin_{f.pk}": si_vide(besoins.get(f"besoin_{f.pk}", 0)) for f in Fonction.objects.all()}


class RegleBesoinForm(forms.ModelForm):
    autres_jours = forms.IntegerField(label=gettext_lazy("Nombre les autres jours"), min_value=0, max_value=50, required=False)

    class Meta:
        model = BesoinType
        fields = ["jours", "sauf_avent", "sauf_careme", "autres_jours"]

    def clean(self):
        d = super().clean()
        if not (d.get("jours") or d.get("sauf_avent") or d.get("sauf_careme")):
            d["autres_jours"] = 0
        d["autres_jours"] = d.get("autres_jours") or 0
        return d


class TypeForm(BesoinsForm):
    langues = ChampLangues()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        actuels = {b.fonction_id: b for b in self.instance.besointype_set.all()} if self.instance.pk else {}
        self.regles = {
            nom: RegleBesoinForm(self.data if self.is_bound else None, prefix=nom, instance=actuels.get(f.pk) or BesoinType(fonction=f))
            for nom, f in self.fonctions.items()
        }

    def equipe(self):
        champs = super().equipe()
        for champ in champs:
            champ.selon_le_jour = self.regles[champ.name]
        return champs

    def clean(self):
        d = super().clean()
        if not all([r.is_valid() for r in self.regles.values()]):
            raise ValidationError(_("Le nombre de personnes « les autres jours » va de 0 à 50."))
        return d

    class Meta:
        model = TypeOffice
        fields = ["nom", "pluriel", "groupe", "affichage", "duree", "lieu", "langues", "choix_celebration", "office_aelf"]
        widgets = {"affichage": PastilleUnique}

    def save(self):
        type_office = super().save()
        for nom, form in self.regles.items():
            besoin = form.save(commit=False)
            besoin.type, besoin.nombre = type_office, self.cleaned_data[nom]
            if besoin.nombre or besoin.autres_jours:
                besoin.save()
            elif besoin.pk:
                besoin.delete()
        return type_office


class TransfertForm(forms.Form):
    """Fait passer tous les offices d'un type à un autre."""

    vers = forms.ModelChoiceField(TypeOffice.objects, label=gettext_lazy("Nouveau type"))
    garder_nom = forms.BooleanField(label_suffix="", required=False, initial=True)
    confirmer = forms.BooleanField(label_suffix="")

    def __init__(self, *args, type_office, **kwargs):
        super().__init__(*args, **kwargs)
        self.type = type_office
        self.offices = Office.objects.filter(type=type_office)
        n = self.offices.count()
        self.fields["vers"].queryset = TypeOffice.objects.exclude(pk=type_office.pk)
        self.fields["garder_nom"].label = _("Garder « %s » comme titre des offices qui n'en ont pas") % type_office
        self.fields["confirmer"].label = (
            ngettext("Je confirme le transfert de %d office", "Je confirme le transfert de %d offices", n) % n
        )

    def save(self):
        """Renvoie le nombre d'offices transférés. Les équipes, horaires et lieux restent ceux de chaque office."""
        if self.cleaned_data["garder_nom"]:
            self.offices.filter(titre="").update(titre=self.type.nom)
        for habitude in self.type.habitude_set.all():
            habitude.reporter(type=self.cleaned_data["vers"])
        return self.offices.update(type=self.cleaned_data["vers"])


class FusionForm(forms.Form):
    """Fait passer à une autre fonction tout ce qui dépend de celle-ci."""

    vers = forms.ModelChoiceField(Fonction.objects, label=gettext_lazy("Nouvelle fonction"))
    supprimer = forms.BooleanField(label_suffix="", required=False, initial=True)
    confirmer = forms.BooleanField(label_suffix="")

    def __init__(self, *args, fonction, **kwargs):
        super().__init__(*args, **kwargs)
        self.fonction = fonction
        self.fields["vers"].queryset = Fonction.objects.exclude(pk=fonction.pk)
        self.fields["supprimer"].label = _("Supprimer ensuite « %s »") % fonction
        nombres = {
            "postes": fonction.poste_set.count(),
            "types": fonction.besointype_set.count(),
            "personnes": fonction.personnes.count() + fonction.exterieurs.count(),
        }
        self.fields["confirmer"].label = (
            _("Je confirme le transfert : %(personnes)d personne(s), %(postes)d poste(s) d'offices, %(types)d type(s) d'office")
            % nombres
        )

    def save(self):
        ancienne, nouvelle = self.fonction, self.cleaned_data["vers"]
        nouvelle.personnes.add(*ancienne.personnes.all())
        nouvelle.exterieurs.add(*ancienne.exterieurs.all())
        ancienne.personnes.clear()
        ancienne.exterieurs.clear()
        for poste in ancienne.poste_set.exclude(personne=None, exterieur=None):
            # Qui tenait les deux au même office n'en garde qu'un, le confirmé s'il y en a un ; l'autre est à pourvoir.
            if double := nouvelle.poste_set.filter(office=poste.office_id, personne=poste.personne_id, exterieur=poste.exterieur_id).first():
                (double if poste.confirme else poste).affecter(None)
        ancienne.poste_set.update(fonction=nouvelle)
        for avis in AvisEnAttente.objects.filter(fonctions__contains=[ancienne.pk]):  # sinon « Votre poste a changé » partirait à tort
            avis.fonctions = sorted({nouvelle.pk if pk == ancienne.pk else pk for pk in avis.fonctions})
            avis.save()
        for besoin in ancienne.besointype_set.select_related("type"):
            if deja := besoin.type.besointype_set.filter(fonction=nouvelle).first():
                deja.reunir(besoin)
                deja.save()
                besoin.delete()
            else:
                besoin.fonction = nouvelle
                besoin.save()
        for habitude in ancienne.habitude_set.all():
            habitude.reporter(fonction=nouvelle)
        deja = Candidature.objects.filter(fonction=nouvelle)
        for c in ancienne.candidature_set.all():
            if deja.filter(office=c.office_id, personne=c.personne_id, exterieur=c.exterieur_id).exists():
                c.delete()
            else:
                c.fonction = nouvelle
                c.save()
        nouvelle.inclut.add(*ancienne.inclut.exclude(pk=nouvelle.pk))
        for f in ancienne.incluse_dans.exclude(pk=nouvelle.pk):
            f.inclut.add(nouvelle)
        for relation in Fonction._meta.related_objects:  # ce que d'autres modules relient à une fonction
            if relation.many_to_many and relation.related_model._meta.app_label != "planning":
                for objet in getattr(ancienne, relation.get_accessor_name()).all():
                    getattr(objet, relation.field.name).add(nouvelle)
                    getattr(objet, relation.field.name).remove(ancienne)
        if self.cleaned_data["supprimer"]:
            ancienne.delete()


class OfficeCreationForm(BesoinsForm):
    date = champ_date(gettext_lazy("Date"))
    heure = champ_heure(gettext_lazy("Heure"))
    duree = forms.IntegerField(
        label=gettext_lazy("Durée en minutes"),
        required=False,
        validators=DUREE,
    )
    langues = ChampLangues()
    repetition = forms.ChoiceField(
        label=gettext_lazy("Répéter"),
        required=False,
        choices=[
            ("", gettext_lazy("Une fois")),
            *((cle, texte) for cle, (texte, _r) in REPETITIONS.items()),  # assistant et connecteur ; l'écran : les trois autres
            (PERSONNALISEE, gettext_lazy("Certains jours")),
            (MENSUELLE, gettext_lazy("Chaque mois")),
        ],
    )
    jusqu_au = champ_date(
        gettext_lazy("Jusqu'au"), required=False, help_text=gettext_lazy("Un an au plus après la date.")
    )
    occurrences = forms.IntegerField(
        label=gettext_lazy("Ou après"),
        required=False,
        min_value=1,
        max_value=366,
        help_text=gettext_lazy("offices. La série s'arrête à la première des deux limites."),
    )
    intervalle = forms.IntegerField(
        label=gettext_lazy("Tous les"),
        required=False,
        min_value=1,
        max_value=99,
    )
    unite = forms.ChoiceField(
        label=gettext_lazy("Tous les (unité)"), required=False, choices=UNITES, widget=PastilleUnique
    )
    jours_semaine = forms.MultipleChoiceField(
        label=gettext_lazy("Jours de la semaine"),
        required=False,
        choices=enumerate(
            [gettext_lazy("Lundi"), gettext_lazy("Mardi"), gettext_lazy("Mercredi"), gettext_lazy("Jeudi"), gettext_lazy("Vendredi"), gettext_lazy("Samedi"), gettext_lazy("Dimanche")]
        ),
        widget=Pastilles,
        help_text=gettext_lazy("Aucun : le jour de la première date."),
    )
    mensuel = forms.ChoiceField(
        label=gettext_lazy("Chaque mois"),
        required=False,
        choices=[
            ("date", gettext_lazy("Le même jour du mois (ex. le 12)")),
            ("rang", gettext_lazy("Le même jour de la semaine (ex. le 2e dimanche)")),
            ("dernier", gettext_lazy("Le dernier (ex. le dernier dimanche)")),
        ],
        widget=PastilleUnique,
        initial="date",
    )
    moments = forms.ModelMultipleChoiceField(
        None,
        label=gettext_lazy("Programme"),
        required=False,
    )

    anticipee = forms.BooleanField(
        label=gettext_lazy("Messe anticipée"),
        label_suffix="",
        required=False,
        help_text=gettext_lazy(
            "Le samedi soir et les veilles de solennité, célébrer la messe du lendemain. Sans effet les autres jours."
        ),
    )

    class Meta:
        model = Office
        fields = ["type", "date", "heure", "duree", "lieu", "titre", "langues", "note", "anticipee", "repetition", "jusqu_au"]

    def __init__(self, *args, **kwargs):
        from repertoire.models import Moment  # le planning ne dépend du répertoire que pour ce choix

        super().__init__(*args, **kwargs)
        self.offices, self.saints = [], []  # saints : (jour, nom, coché) d'une série de messes
        self.fields["moments"].queryset = Moment.objects.all()
        for champ in self.fonctions:  # vide : le besoin du type
            self.fields[champ].required, self.fields[champ].initial = False, None
        choisi = str(self["type"].value() or "")
        type_office = TypeOffice.objects.filter(pk=choisi).first() if choisi.isdecimal() else None
        aides = heritage(type_office) if type_office else {}
        if type_office:  # les langues du type sont cochées d'avance, sans texte d'aide
            self.initial["langues"] = type_office.langues
        for champ in ("titre", "duree", "lieu", *self.fonctions):
            if champ in self.fields:
                self.fields[champ].help_text = aides.get(champ) or si_vide()
        self.aide_programme = self.defauts()[type_office.pk]["aides"]["moments"] if type_office else si_vide()

    def moments_choisis(self):
        """Dans l'ordre envoyé par le formulaire ; `creation.js` remplit la liste avec celui du type."""
        envoyes = self.data.getlist("moments") if self.is_bound else []
        connus = {str(m.pk): m for m in self.fields["moments"].queryset}
        return [connus[pk] for pk in envoyes if pk in connus]

    def moments_groupes(self):
        return self.fields["moments"].queryset.model.par_etiquette()

    def moments_tous(self):
        return self.fields["moments"].queryset.all()

    REPETITION = ("repetition", "jusqu_au", "occurrences", "intervalle", "unite", "jours_semaine", "mensuel")

    def principaux(self):
        return [c for c in super().principaux() if c.name not in (*self.REPETITION, "moments")]

    def restreints(self):
        """Les moments du programme qui ne sont prévus que certains jours, avec leur règle."""
        from repertoire.models import LigneType

        envoyes = self.data.getlist("moments")
        lignes = LigneType.objects.filter(programme__type=self.cleaned_data.get("type")).select_related("moment").order_by("ordre")
        return [f"{x.moment} ({x.regle})" for x in lignes if x.regle and (not envoyes or str(x.moment_id) in envoyes)]

    def sans_jours_saints(self, dates):
        """Une série de messes saute le Vendredi et le Samedi saints, sauf ceux cochés."""
        noms, voulus = {2: _("Vendredi saint"), 1: _("Samedi saint")}, self.data.getlist("saints")
        self.saints = [
            (j, nom, j.isoformat() in voulus) for j in dates if (nom := noms.get((paques(j.year) - j).days))
        ]
        exclus = {j for j, _nom, coche in self.saints if not coche}
        if not (dates := [j for j in dates if j not in exclus]):
            raise ValidationError(_("Aucun office à créer : cochez au moins un des jours saints."))
        return dates

    def defauts(self):
        """Pour chaque type, les textes d'aide et l'ordre du programme, que `creation.js` suit selon le type choisi."""
        from repertoire.models import ProgrammeType

        programmes = {p.type_id: list(p.lignetype_set.select_related("moment")) for p in ProgrammeType.objects.all()}
        nommer = lambda x: f"{x.moment} ({x.regle})" if x.regle else x.moment.nom  # noqa: E731
        return {
            t.pk: {
                "aides": heritage(t)
                | {"moments": si_vide(", ".join(nommer(x) for x in programmes.get(t.pk, [])) or _("aucun"))},
                "programme": [x.moment_id for x in programmes.get(t.pk, [])],
                "langues": t.langues.split(),
            }
            for t in TypeOffice.objects.all()
        }

    def clean(self):
        d = super().clean()
        if self.errors:
            return d
        dates = [d["date"]]
        if d["repetition"]:
            libre = d["repetition"] in (PERSONNALISEE, MENSUELLE)
            dates = self.dates(d["date"], d["jusqu_au"], d["occurrences"], self.regle(d), not libre)
            if len(dates) > 1 and d["type"].office_aelf == TypeOffice.OfficeAelf.MESSE:
                dates = self.sans_jours_saints(dates)
        serie = uuid4() if len(dates) > 1 else None
        liturgie = calendrier(dates[0], dates[-1] + timedelta(days=1)) if d["anticipee"] and d["type"].choix_celebration else {}
        d["moments"] = self.ordre_propre(d["type"], d["moments"])
        langues = (d["langues"] or d["type"].langues) if "langues" in self.fields else Instance.objects.get().langue_unique
        self.offices = []
        for jour in dates:
            office = Office(
                type=d["type"],
                titre=d["titre"],
                lieu=d["lieu"] or d["type"].lieu,
                langues=langues,
                note=d["note"],
                serie=serie,
            )
            office.placer(jour, d["heure"], d["duree"] or d["type"].duree)
            if liturgie and anticipee_par_defaut(liturgie[jour], liturgie[jour + timedelta(days=1)]):
                office.celebration = ANTICIPEE
            self.offices.append(office)
        return d

    def ordre_propre(self, type_office, moments):
        """L'ordre choisi ; rien s'il est celui du type, que le programme suivra à son ouverture."""
        from repertoire.models import ProgrammeType

        envoyes = self.data.getlist("moments")
        moments = sorted(moments, key=lambda m: envoyes.index(str(m.pk)))
        modele = ProgrammeType.objects.filter(type=type_office).first()
        return [] if modele and moments == list(modele.moments) else moments

    def regle(self, d):
        if d["repetition"] not in (PERSONNALISEE, MENSUELLE):
            return REPETITIONS[d["repetition"]][1]
        n, unite = d["intervalle"] or 1, "mois" if d["repetition"] == MENSUELLE else d["unite"] or "semaine"
        jours = {int(j) for j in d["jours_semaine"]}
        mois = d["mensuel"] or "date"
        return lambda debut, j: regle_personnalisee(debut, j, n, unite, jours, mois)

    def dates(self, debut, fin, occurrences, retenu, strict):
        if not (fin or occurrences):
            raise ValidationError({"jusqu_au": _("Indiquez la fin de la répétition.")})
        limite = debut + timedelta(days=366)
        if fin and not debut <= fin <= limite:
            raise ValidationError({"jusqu_au": _("Cette date doit suivre la première, d'un an au maximum.")})
        # Personnalisée : la série commence à la première date retenue, qui peut suivre celle saisie.
        if strict and not retenu(debut, debut):
            raise ValidationError({"date": _("La première date ne correspond pas à la répétition choisie.")})
        jours = (debut + timedelta(days=n) for n in range(((fin or limite) - debut).days + 1))
        retenues = [jour for jour in jours if retenu(debut, jour)]
        return retenues[:occurrences] if occurrences else retenues

    def save(self):
        from repertoire.models import Ligne, LigneType, Programme

        Office.objects.bulk_create(self.offices)
        d = self.cleaned_data
        jours = genres(self.offices)
        selon = {genre: d["type"].besoins(genre) for genre in set(jours)}
        choisis = {f: d[nom] for nom, f in self.fonctions.items() if d[nom] is not None}
        Poste.objects.bulk_create(
            Poste(office=office, fonction=fonction)
            for office, genre in zip(self.offices, jours)
            for fonction, nombre in (selon[genre] | choisis).items()
            for _i in range(nombre)
        )
        if d["moments"]:  # sinon le programme se crée à l'ouverture, depuis le programme type
            programmes = Programme.objects.bulk_create(Programme(office=office) for office in self.offices)
            # Une série garde les règles du type ; pour un office seul, ce qui est choisi est respecté.
            regles = {x.moment_id: x for x in LigneType.objects.filter(programme__type=d["type"])} if len(self.offices) > 1 else {}
            Ligne.objects.bulk_create(
                Ligne(programme=p, ordre=n, moment=m, partagee=bool(m.partage_id))
                for p, genre in zip(programmes, jours)
                for n, m in enumerate(d["moments"], 1)
                if m.pk not in regles or regles[m.pk].prevu(*genre)
            )
        return self.offices


class OfficeForm(BesoinsForm):
    date = champ_date(gettext_lazy("Date"))
    heure = champ_heure(gettext_lazy("Heure"))
    duree = forms.IntegerField(label=gettext_lazy("Durée en minutes"), validators=DUREE)
    langues = ChampLangues()

    class Meta:
        model = Office
        fields = ["type", "date", "heure", "duree", "lieu", "titre", "langues", "note"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["titre"].help_text = si_vide(self.instance.type)
        debut = localtime(self.instance.debut)
        self.initial |= {"date": debut.date(), "heure": debut.time(), "duree": self.instance.duree}
        if self.instance.serie:
            self.fields["suivants"] = champ_suivants(gettext_lazy("Reporter ces changements sur les suivants de la série"))

    def defauts(self):
        return {t.pk: {"aides": {"titre": si_vide(t)}} for t in TypeOffice.objects.all()}

    def clean(self):
        # À lire avant que l'office ne change de date.
        self.suivants = list(self.instance.suivants()) if self.data.get("suivants") else []
        d = super().clean()
        if self.errors:
            return d
        self.instance.placer(d["date"], d["heure"], d["duree"])
        # Seul ce qui change est reporté : les autres particularités de chaque office restent.
        changes = set(self.changed_data)
        for office in self.suivants:
            for nom in changes & {"type", "titre", "lieu", "langues", "note"}:
                setattr(office, nom, d[nom])
            if changes & {"date", "heure", "duree"}:
                debut = localtime(office.debut)
                office.placer(
                    debut.date() + (d["date"] - self.initial["date"]),
                    d["heure"] if "heure" in changes else debut.time(),
                    d["duree"] if "duree" in changes else office.duree,
                )
        return d

    def save(self):
        besoins = self.besoins_changes()
        self.offices = [super().save(), *self.suivants]
        self.retires = []
        for office in self.offices:
            office.save()
            self.retires += office.regler_besoins(besoins)
        if {"date", "heure"} & set(self.changed_data) and Instance.objects.get().mode_affectation != Instance.Mode.OFFICE:
            # La date a changé : chacun doit confirmer à nouveau.
            Poste.objects.filter(office__in=self.offices).exclude(personne=None).update(confirme=False)
        return self.instance


def champ_suivants(label):
    return forms.BooleanField(label=label, label_suffix="", required=False)


class SuppressionForm(forms.Form):
    """Pour un office d'une série : une date, la suite, ou tout. Plusieurs dates demandent une seconde vérification."""

    UN, SUIVANTS, TOUS = "un", "suivants", "tous"

    portee = forms.ChoiceField(label=gettext_lazy("Supprimer"), widget=PastilleUnique, initial=UN)
    confirmer = forms.BooleanField(
        label=gettext_lazy("Je confirme la suppression de plusieurs offices"), label_suffix="", required=False
    )

    def __init__(self, *args, office, **kwargs):
        super().__init__(*args, **kwargs)
        self.lots = {
            self.UN: [office],
            self.SUIVANTS: [office, *office.suivants()],
            self.TOUS: list(Office.objects.filter(serie=office.serie, fin__gt=now())),  # le passé reste
        }
        textes = {self.UN: _("Cet office"), self.SUIVANTS: _("Lui et les suivants (%d)"), self.TOUS: _("Toute la série à venir (%d)")}
        self.fields["portee"].choices = [
            (cle, textes[cle] % len(lot) if "%" in textes[cle] else textes[cle]) for cle, lot in self.lots.items()
        ]

    def clean(self):
        d = super().clean()
        if not self.errors and len(self.lots[d["portee"]]) > 1 and not d["confirmer"]:
            raise ValidationError({"confirmer": _("Cochez cette case pour supprimer plusieurs offices.")})
        return d

    def offices(self):
        return self.lots[self.cleaned_data["portee"]]


class ConfirmationForm(forms.Form):
    confirmer = forms.BooleanField(label_suffix="")

    def __init__(self, *args, texte, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["confirmer"].label = texte


class ChoixPersonne(forms.Select):
    """Liste déroulante où chaque personne garde sa couleur."""

    VACANT = "--p:#c0271f;--t:#ffffff"

    def __init__(self):
        super().__init__({"class": "personne", "data-teinte": ""})
        self.styles = {}

    def get_context(self, name, value, attrs):
        return super().get_context(name, value, {**(attrs or {}), "style": self.styles.get(value, self.VACANT)})

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        option["attrs"]["style"] = self.styles.get(value, self.VACANT)
        return option


def proposables(postes):
    """{fonction: (volontaires, {clé: personne qui peut la tenir})} pour ces postes d'un même office : lu une fois par fonction."""
    volontaires = {}
    for c in Candidature.objects.filter(office__in={p.office_id for p in postes}).exclude(personne=None).select_related("personne"):
        volontaires.setdefault(c.fonction_id, []).append(c.personne)
    return {f.pk: (volontaires.get(f.pk, []), competents(f)) for f in {p.fonction for p in postes}}


class AffectationForm(forms.Form):
    """Choisir qui tient un poste : volontaires d'abord, puis comptes actifs et extérieurs."""

    # La valeur affichée est renvoyée aussi : un poste resté tel quel n'efface pas ce qu'un autre responsable a changé.
    titulaire = forms.ChoiceField(required=False, widget=ChoixPersonne, show_hidden_initial=True)

    def __init__(self, *args, poste, bloquants, alertes, equipe=None, **kwargs):
        """`equipe` : `proposables` de toute l'équipe, réglée en même temps ; les doublons se contrôlent alors sur l'ensemble."""
        super().__init__(*args, auto_id=f"poste_{poste.pk}_%s", prefix=f"poste{poste.pk}" if equipe else None, **kwargs)
        self.poste = poste
        if equipe:
            self.fields["titulaire"].widget.attrs |= {"form": "equipe", "data-fonction": poste.fonction_id}
        volontaires, self.titulaires = (equipe or proposables([poste]))[poste.fonction_id]
        actuel = poste.titulaire
        # La personne en place reste proposée, même si elle a perdu la fonction ou son compte.
        if actuel and cle(actuel) not in self.titulaires:
            tous = trier([*self.titulaires.values(), actuel])
            self.titulaires = {cle(t): t for t in sorted(tous, key=lambda t: isinstance(t, Exterieur))}
        if not equipe:
            autres = Poste.objects.filter(office=poste.office_id).exclude(pk=poste.pk)
            if Instance.objects.get().double_poste:  # mais jamais deux fois le même
                autres = autres.filter(fonction=poste.fonction_id)
            pris = {p.titulaire for p in autres.select_related("personne", "exterieur")}
            self.titulaires = {c: t for c, t in self.titulaires.items() if t not in pris}
        self.indisponibles = [
            f"{t} ({', '.join(bloquants[t])})" for t in self.titulaires.values() if t in bloquants and t != actuel
        ]
        self.titulaires = {c: t for c, t in self.titulaires.items() if t not in bloquants or t == actuel}
        groupes = {_("Volontaires"): [], _("Utilisateurs"): [], _("Extérieurs"): []}
        for c, titulaire in self.titulaires.items():
            groupe = (
                _("Volontaires") if titulaire in volontaires else _("Utilisateurs") if c[0] == "u" else _("Extérieurs")
            )
            groupes[groupe].append((c, " – ".join([str(titulaire), *alertes.get(titulaire, [])])))
        self.fields["titulaire"].choices = [("", _("À pourvoir")), *((g, c) for g, c in groupes.items() if c)]
        self.fields["titulaire"].widget.styles = {c: t.style for c, t in self.titulaires.items()}
        self.fields["titulaire"].label = poste.fonction.nom
        self.alertes = bloquants.get(actuel, []) + alertes.get(actuel, [])
        self.initial["titulaire"] = next((c for c, t in self.titulaires.items() if t == actuel), "")

    def champ(self):
        return self["titulaire"].as_widget() + self["titulaire"].as_hidden({"form": "equipe"}, only_initial=True)

    def choisi(self):
        return self.titulaires.get(self.cleaned_data["titulaire"])


class CompetencesInput(Pastilles):
    template_name = "planning/competences.html"

    def optgroups(self, *args):
        self.inclusions = {f.pk: [i.pk for i in f.inclut.all()] for f in Fonction.objects.prefetch_related("inclut")}
        return super().optgroups(*args)

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        option["attrs"]["data-inclut"] = " ".join(map(str, self.inclusions.get(value.value, [])))
        return option


class CompetencesForm(NomsUrl, forms.Form):
    noms_url = {"competences": "roles"}
    competences = forms.ModelMultipleChoiceField(
        Fonction.objects.all(),
        label=gettext_lazy("Fonctions"),
        required=False,
        widget=CompetencesInput,
    )


class PublicationForm(NomsUrl, forms.Form):
    noms_url = {"du": "from", "au": "to"}
    du = champ_date(gettext_lazy("Du"))
    au = champ_date(gettext_lazy("Au"))

    def clean(self):
        d = super().clean()
        if not self.errors and d["au"] < d["du"]:
            raise ValidationError({"au": _("Cette date doit suivre la première.")})
        return d


class AttributionForm(PublicationForm):
    def clean(self):
        d = super().clean()
        if not self.errors and (d["au"] - d["du"]).days > 366:
            raise ValidationError({"au": _("Un an au plus.")})
        return d


class HabitudeForm(forms.ModelForm):
    """La personne et la fonction ne changent plus ensuite : pour quelqu'un d'autre, une autre habitude."""

    qui = forms.ChoiceField(label=gettext_lazy("Personne"))
    heure = champ_heure(gettext_lazy("Heure"))
    debut = champ_date(gettext_lazy("À partir du"))
    fin = champ_date(gettext_lazy("Jusqu'au"), required=False, help_text=gettext_lazy("Vide : sans fin."))

    class Meta:
        model = Habitude
        fields = ["qui", "fonction", "type", "jour", "heure", "debut", "fin"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            personnes = [self.instance.titulaire]
            self.initial["qui"] = cle(self.instance.titulaire)
            self.fields["qui"].disabled = self.fields["fonction"].disabled = True
            self.fields["retirer"] = champ_suivants(gettext_lazy("Retirer aussi cette personne des offices à venir qui ne correspondent plus"))
        else:
            comptes = Utilisateur.objects.filter(is_active=True, competences__isnull=False).distinct()
            personnes = [*trier(comptes), *trier(Exterieur.objects.filter(competences__isnull=False).distinct())]
        self.personnes = {cle(p): p for p in personnes}
        self.fields["qui"].choices = [("", "---------"), *self.personnes.items()]

    def clean(self):
        d = super().clean()
        if not self.instance.pk and (qui := d.get("qui")):
            if (fonction := d.get("fonction")) and qui not in competents(fonction):
                raise ValidationError({"qui": _("Cette personne n'a pas cette fonction.")})
            self.instance.exterieur = p if isinstance(p := self.personnes[qui], Exterieur) else None
            self.instance.personne = None if self.instance.exterieur else p
        return d


class SuppressionPeriodeForm(PublicationForm):
    type = forms.ModelMultipleChoiceField(TypeOffice.objects, label=gettext_lazy("Types d'office"), widget=Pastilles)
    field_order = ["type"]


class AbsenceForm(forms.ModelForm):
    du = champ_date(gettext_lazy("Du"))
    heure_debut = champ_heure(
        gettext_lazy("À partir de"), required=False, help_text=gettext_lazy("Vide : dès le début de la journée.")
    )
    au = champ_date(gettext_lazy("Au"), required=False, help_text=gettext_lazy("Vide : le même jour."))
    heure_fin = champ_heure(
        gettext_lazy("Jusqu'à"), required=False, help_text=gettext_lazy("Vide : jusqu'à la fin de la journée.")
    )

    class Meta:
        model = Absence
        fields = ["personne", "du", "heure_debut", "au", "heure_fin", "motif"]

    def __init__(self, *args, pour_autrui, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["personne"].queryset = actifs = Utilisateur.objects.filter(is_active=True)
        self.fields["personne"].choices = [(p.pk, p) for p in trier(actifs)]
        if not pour_autrui:
            del self.fields["personne"]

    def clean(self):
        d = super().clean()
        if self.errors:
            return d
        du, au = d["du"], d["au"] or d["du"]
        # Comparer à None : minuit est une heure valable.
        debut = datetime.combine(du, time.min if d["heure_debut"] is None else d["heure_debut"])
        if d["heure_fin"] is None:
            fin = datetime.combine(au + timedelta(days=1), time.min)
        else:
            fin = datetime.combine(au, d["heure_fin"])
        if fin <= debut:
            raise ValidationError(_("La fin doit suivre le début."))
        self.instance.debut, self.instance.fin = from_current_timezone(debut), from_current_timezone(fin)
        return d


class PeriodeAelfForm(forms.Form):
    """Jours à lire chez AELF : un appel par jour, d'où la limite."""

    debut = champ_date(gettext_lazy("Du"), initial=localdate)
    fin = champ_date(gettext_lazy("Au"), initial=lambda: localdate() + timedelta(days=365))

    def clean(self):
        d = super().clean()
        if d.get("debut") and d.get("fin") and not 0 <= (d["fin"] - d["debut"]).days <= 366:
            self.add_error("fin", _("Choisissez une date après le début, un an plus tard au maximum."))
        return d
