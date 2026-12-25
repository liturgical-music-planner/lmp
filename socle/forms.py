from email.utils import getaddresses
from io import BytesIO

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from django import forms
from django.apps import apps
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm, PasswordResetForm
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.core.files.base import ContentFile
from django.db import transaction
from django.template import loader
from django.urls import reverse
from django.utils.crypto import get_random_string
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import override
from PIL import Image

from . import debit, demo, donnees, versions
from .confirmations import ACTIONS
from .droits import catalogue, code, dernier_administrateur, droits, journaliser, par_categorie
from .emails import CHOIX, CONFIRMABLES, ETATS, GROUPES, HTML_MAX, LIENS_MAX, MODELES, ORANGE, ORIGINE, PIED_MAX, ROUGE, VERT, action, actuel, envoyer_compte, lien_valide, mail_configure, permises, reglages, variables_inconnues, verifier_html
from .fuseau import valides as fuseaux
from .langues import langue_de, langue_instance
from .feuille import VARIABLES, VARIABLES_COUVERTURE, couverture_origine, entete_origine
from .feuille import variables_inconnues as entete_inconnues
from .models import LIMITES, PALETTE, ImageMediatheque, Instance, Lieu, Niveau, Notification, ReglageEmail, Semaine, Utilisateur, VersionPubliee


class NomsUrl:
    """`noms_url` : nom envoyé (et vu dans l'adresse, en anglais) pour un champ au nom interne."""

    def add_prefix(self, nom):
        return super().add_prefix(self.noms_url.get(nom, nom))


class CouleurInput(forms.TextInput):
    """Choix libre d'une couleur, avec des pastilles pour les couleurs proposées."""

    template_name = "socle/couleur.html"

    def __init__(self, couleurs):
        super().__init__({"type": "color"})
        self.couleurs = couleurs
        self.prises = {}  # couleur -> noms de ceux qui l'ont déjà : on le signale, sans bloquer

    def get_context(self, *args):
        return super().get_context(*args) | {"couleurs": [(c, n, self.prises.get(c, "")) for c, n in self.couleurs]}


class Pastilles(forms.CheckboxSelectMultiple):
    """Choix multiples en boutons ronds sur une ligne."""

    template_name = "socle/pastilles.html"


class LieuForm(forms.ModelForm):
    class Meta:
        model = Lieu
        fields = ["nom", "adresse", "occupe_aussi"]
        widgets = {"occupe_aussi": Pastilles}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        autres = Lieu.objects.exclude(pk=self.instance.pk)
        self.fields["occupe_aussi"].queryset = autres
        if not autres:
            del self.fields["occupe_aussi"]


class ListeLangues(forms.CheckboxSelectMultiple):
    """Bouton « + » ouvrant une liste à cocher, filtrée pendant la frappe (`socle.js`)."""

    template_name = "socle/langues.html"
    principales = 0  # nombre de langues montrées hors du « + », en tête de liste

    def get_context(self, *args):
        contexte = super().get_context(*args)
        options = [o for _g, os, _i in contexte["widget"]["optgroups"] for o in os]
        return contexte | {"premieres": options[: self.principales], "autres": options[self.principales :]}


class ChampLangues(forms.MultipleChoiceField):
    """Langues cochées, enregistrées en un texte dans l'ordre des choix : « FR IT » ou « Français, Latin »."""

    def __init__(self, choices, separateur=" ", principales=0, **options):
        widget = ListeLangues()
        widget.principales = principales
        super().__init__(label=gettext_lazy("Langues"), choices=choices, required=False, widget=widget, **options)
        self.separateur = separateur

    def prepare_value(self, value):
        return [v.strip() for v in value.split(self.separateur.strip() or None) if v.strip()] if isinstance(value, str) else value

    def has_changed(self, initial, data):
        return super().has_changed(self.prepare_value(initial), data)

    def clean(self, value):
        choisies = super().clean(value)
        return self.separateur.join(code for code, _nom in self.choices if code in choisies)


class PastilleUnique(forms.RadioSelect):
    """Un seul choix, pour les listes courtes."""

    template_name = "socle/pastilles.html"


ESSAIS_MAX = 10
BLOCAGE = 5 * 60


class ConnexionForm(AuthenticationForm):
    """Bloque un email quelques minutes après trop d'échecs."""

    # Limite : compteur en mémoire, juste tant que gunicorn n'a qu'un processus ; sinon, cache partagé.
    def clean(self):
        saisi = self.cleaned_data.get("username", "").lower()
        cle = f"connexion:{hash(saisi)}"
        # Démo : ses identifiants sont publics, un visiteur ne doit pas pouvoir les bloquer pour tous (l'IP, si).
        partage = settings.DEMO and saisi in (demo.CHEF, demo.MUSICIEN)
        if (not partage and cache.get(cle, 0) >= ESSAIS_MAX) or debit.bloque(self.request):
            raise ValidationError(_("Trop d'essais. Réessayez dans quelques minutes."))
        try:
            donnees = super().clean()
        except ValidationError:
            debit.echec(self.request)
            cache.add(cle, 0, BLOCAGE)
            if cache.incr(cle) == ESSAIS_MAX and not settings.DEMO:  # démo : rien au journal
                detail = _("%d mots de passe refusés de suite") % ESSAIS_MAX
                email = self.cleaned_data.get("username", "")
                journaliser(gettext_lazy("Sans compte"), gettext_lazy("Connexion bloquée quelques minutes"), email, detail, Niveau.CRITICAL)
            raise
        if self.get_user():  # sans mot de passe saisi, Django ne vérifie rien : ce n'est pas une réussite
            cache.delete(cle)
        return donnees


class OubliForm(PasswordResetForm):
    """Le même e-mail que celui de Django, par l'envoi commun : mise en page, bouton et texte seul en secours."""

    def send_mail(self, sujet, gabarit, contexte, from_email, to_email, html_email_template_name=None):
        chemin = reverse("password_reset_confirm", kwargs={"uidb64": contexte["uid"], "token": contexte["token"]})
        lien = f"{contexte['protocol']}://{contexte['domain']}{chemin}"
        with override(langue_de(contexte["user"])):
            sujet = "".join(loader.render_to_string(sujet, contexte).splitlines())
            envoyer_compte("oubli", to_email, sujet, loader.render_to_string(gabarit, contexte), lien, _("Choisir mon mot de passe"))


class ProfilForm(forms.ModelForm):
    notifications = forms.MultipleChoiceField(
        label=gettext_lazy("Recevoir les notifications"),
        choices=Notification.Genre.choices,
        required=False,
        widget=Pastilles,
        help_text=gettext_lazy("Un genre décoché ne vous parvient plus. Celles déjà reçues restent."),
    )

    class Meta:
        model = Utilisateur
        fields = ["prenom", "nom", "telephone", "telephone_pro", "langue", "debut_semaine", "urgentes"]
        widgets = {"debut_semaine": PastilleUnique}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["debut_semaine"].choices = Semaine.choices  # sans choix vide
        self.fields["langue"].choices = [("", _("Celle de l'instance (%s)") % dict(settings.LANGUAGES)[langue_instance()]), *settings.LANGUAGES]
        self.fields["urgentes"].label_suffix = ""
        self.initial["notifications"] = [g for g in Notification.Genre.values if g not in self.instance.sans_notifications]

    def save(self):
        recues = self.cleaned_data["notifications"]
        self.instance.sans_notifications = [g for g in Notification.Genre.values if g not in recues]
        super().save(commit=False)
        self.instance.save(update_fields=[*self._meta.fields, "sans_notifications"])  # ni droits, ni état, ni mot de passe
        return self.instance


class NomPrenomForm(forms.ModelForm):
    """Nom et prénom à compléter : vides, ou encore l'ancienne valeur par défaut de la ligne de commande."""

    class Meta:
        model = Utilisateur
        fields = ["prenom", "nom"]

    def clean(self):
        for champ in self.fields:
            if self.cleaned_data.get(champ, "").strip().casefold() == {"prenom": "prénom", "nom": "nom"}[champ]:
                self.add_error(champ, _("Indiquez votre vrai nom."))
        return super().clean()


class UtilisateurForm(forms.ModelForm):
    class Meta:
        model = Utilisateur
        fields = ["prenom", "nom", "email", "telephone", "telephone_pro", "couleur", *LIMITES, "salarie", "mineur", "majeur_le"]
        widgets = {"couleur": CouleurInput([(c, c) for c in PALETTE]), "majeur_le": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def clean_email(self):
        email = self.cleaned_data["email"]
        if "email" not in self.changed_data:  # un doublon existant n'empêche pas de modifier le reste
            return email
        try:  # le module des extérieurs est facultatif
            Exterieur = apps.get_model("planning", "Exterieur")
        except LookupError:
            return email
        if Exterieur.objects.filter(email__iexact=email).exists():
            raise ValidationError(_("Cet e-mail est déjà utilisé par un compte ou un extérieur."))
        return email

    def save(self, commit=True):
        if not (commit and self.instance.pk):
            return super().save(commit)
        super().save(commit=False)
        self.instance.save(update_fields=self._meta.fields)  # ni droits, ni état, ni mot de passe
        return self.instance

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial["couleur"] = Utilisateur.prochaine_couleur()
        prises = {}
        for compte in Utilisateur.objects.exclude(pk=self.instance.pk).filter(couleur__in=PALETTE):
            prises.setdefault(compte.couleur, []).append(str(compte))
        self.fields["couleur"].widget.prises = {c: ", ".join(noms) for c, noms in prises.items()}
        if not Instance.objects.get().charge_exceptions:
            for nom in LIMITES:
                del self.fields[nom]
        if not (Instance.objects.get().mineurs_nominatifs or self.instance.mineur):
            del self.fields["mineur"], self.fields["majeur_le"]
        for nom in ("salarie", "mineur"):  # cases à cocher : pas de « : »
            if nom in self.fields:
                self.fields[nom].label_suffix = ""


COULEURS = [
    ("#2b4263", gettext_lazy("Bleu liturgique")),
    ("#0f4c5c", gettext_lazy("Bleu pétrole")),
    ("#233f87", gettext_lazy("Bleu roi")),
    ("#7a1f35", gettext_lazy("Bordeaux")),
    ("#2c5a3a", gettext_lazy("Vert sapin")),
    ("#4a4f57", gettext_lazy("Ardoise")),
    ("#e3b23c", gettext_lazy("Or")),
]


class IdentiteForm(forms.ModelForm):
    LOGO_MAX = 1024 * 1024

    class Meta:
        model = Instance
        fields = ["service", "nom", "logo", "logo_fond", "favicon", "entete", "entete_centre", "connexion_entete", "connexion_centre"]
        fields += ["couleur", "menu_colore"]
        widgets = {
            "logo": forms.FileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}),
            "favicon": forms.FileInput(attrs={"accept": "image/png,image/jpeg,image/webp"}),
            "couleur": CouleurInput(COULEURS),
            "entete": PastilleUnique,
            "connexion_entete": PastilleUnique,
        }
        help_texts = {
            "logo": gettext_lazy("PNG, JPEG ou WebP, 1 Mo au plus."),
            "favicon": gettext_lazy("Image carrée de préférence : PNG, JPEG ou WebP, 1 Mo au plus."),
            "couleur": gettext_lazy("La couleur du texte s'adapte pour rester lisible."),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for nom in ("logo_fond", "entete_centre", "connexion_centre", "menu_colore"):
            self.fields[nom].label_suffix = ""
        self.ancien_logo = self.instance.logo.name
        self.ancien_favicon = self.instance.favicon.name

    def clean_logo(self):
        return self._image("logo")

    def clean_favicon(self):
        return self._image("favicon")

    def _image(self, champ):
        logo = self.cleaned_data[champ]
        if champ not in self.changed_data:
            return logo
        if logo.size > self.LOGO_MAX:
            raise ValidationError(_("Cette image dépasse 1 Mo. Réduisez-la puis recommencez."))
        debut = logo.read(12)
        logo.seek(0)
        # Le contenu fait foi, pas le nom ni le type annoncés. SVG refusé : il peut contenir du code.
        if debut.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = "png"
        elif debut.startswith(b"\xff\xd8\xff"):
            extension = "jpg"
        elif debut.startswith(b"RIFF") and debut.endswith(b"WEBP"):
            extension = "webp"
        else:
            raise ValidationError(_("Ce format n'est pas accepté. Choisissez une image PNG, JPEG ou WebP."))
        logo.name = f"{champ}-{get_random_string(8)}.{extension}"
        return logo

    def save(self):
        instance = super().save()
        if self.ancien_logo != instance.logo.name:
            effacer_logo(instance, self.ancien_logo)
        if self.ancien_favicon != instance.favicon.name:
            effacer_logo(instance, self.ancien_favicon)
        return instance


def effacer_logo(instance, nom):
    """Supprime le fichier une fois la base enregistrée."""
    if nom:
        transaction.on_commit(lambda: instance.logo.storage.delete(nom))


CONSERVATION = ["journal_debug", "journal_info", "journal_warning", "journal_critical"]


class GeneralForm(forms.ModelForm):
    """Langue et calendrier (l'ancienne page « Général », dont les autres réglages ont leur page)."""

    fuseau = forms.ChoiceField(label=gettext_lazy("Fuseau horaire"), help_text=Instance._meta.get_field("fuseau").help_text)
    langue_unique = forms.ChoiceField(label=gettext_lazy("Langue des offices"), help_text=Instance._meta.get_field("langue_unique").help_text)

    class Meta:
        model = Instance
        fields = ["langue", "fuseau", "debut_semaine", "langues_offices", "langue_unique", "zone_aelf", "aelf_auto"]
        widgets = {"debut_semaine": PastilleUnique}

    def __init__(self, *args, **kwargs):
        from planning.models import LANGUES  # module chargé à la demande

        super().__init__(*args, **kwargs)
        for case in ("langues_offices", "aelf_auto"):
            self.fields[case].label_suffix = ""
        self.fields["langue_unique"].choices = LANGUES.items()
        self.fields["fuseau"].choices = [(nom, nom) for nom in fuseaux()]

    def save(self):
        if "langues_offices" in self.changed_data and self.instance.langues_offices:
            from planning.models import TypeOffice

            # Celle d'avant ce formulaire : les offices existants l'ont reçue, et n'affichent rien s'ils ont celle de leur type.
            TypeOffice.objects.filter(langues="").update(langues=self.initial["langue_unique"])
        return super().save()


class PersonnesForm(forms.ModelForm):
    confirmations = forms.MultipleChoiceField(
        label=gettext_lazy("Demander confirmation avant de"),
        choices=ACTIONS.items(),
        required=False,
        widget=Pastilles,
        help_text=gettext_lazy("Une action décochée s'exécute dès le clic."),
    )

    class Meta:
        model = Instance
        fields = ["tri_personnes", "ecrire_champ", "ecrire_copie"]
        widgets = {n: PastilleUnique for n in ("tri_personnes", "ecrire_champ")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Les deux ordres de tri : l'affichage des noms, lui, est toujours « Prénom Nom ».
        self.fields["tri_personnes"].choices = [
            (Instance.Tri.NOM, gettext_lazy("Par nom")),
            (Instance.Tri.PRENOM, gettext_lazy("Par prénom")),
        ]
        self.initial["confirmations"] = [a for a in ACTIONS if a not in self.instance.sans_confirmation]

    def save(self):
        self.instance.sans_confirmation = [a for a in ACTIONS if a not in self.cleaned_data["confirmations"]]
        return super().save()


class SecuriteForm(forms.ModelForm):
    class Meta:
        model = Instance
        fields = ["double_auth"]
        widgets = {"double_auth": PastilleUnique}


class JournalForm(forms.ModelForm):
    class Meta:
        model = Instance
        fields = ["journal_niveau", *CONSERVATION, "copie_debug"]
        widgets = {"journal_niveau": PastilleUnique}
        help_texts = {**{c: gettext_lazy("En jours ; 0 : ne jamais effacer.") for c in CONSERVATION}, "copie_debug": gettext_lazy("Débogage : reçoit en copie cachée les e-mails d'orgue (jamais ceux de compte : codes, liens, mot de passe). Vide : aucune.")}


class VersionsForm(forms.ModelForm):
    class Meta:
        model = Instance
        fields = ["verifier_version", "canal_versions"]
        widgets = {"canal_versions": PastilleUnique}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["verifier_version"].label_suffix = ""
        self.fields["canal_versions"].choices = Instance._meta.get_field("canal_versions").choices  # sans le choix vide
        self.initial["canal_versions"] = self.instance.canal_versions or versions.canal_installe()

    def clean_canal_versions(self):
        # Pas touché : resté vide, il continue de suivre la version installée.
        return self.cleaned_data["canal_versions"] if "canal_versions" in self.changed_data else self.instance.canal_versions

    def save(self):
        if "canal_versions" in self.changed_data:
            VersionPubliee.objects.all().delete()  # lue pour l'autre canal : la prochaine recherche n'attend pas demain
        return super().save()


class PlanningForm(forms.ModelForm):
    class Meta:
        model = Instance
        fields = ["mode_affectation", "double_poste", *LIMITES, "charge_exceptions", "validite_liens", "exterieurs_se_proposent", "mineurs_nominatifs", "mineurs_desaffecter"]
        fields += ["delai_vacants", "delai_brouillons", "delai_reponses", "rappels", "recap_jour"]
        widgets = {"mode_affectation": PastilleUnique}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for nom in ("double_poste", "charge_exceptions", "rappels", "exterieurs_se_proposent", "mineurs_nominatifs", "mineurs_desaffecter"):
            self.fields[nom].label_suffix = ""


GARDE = {
    "logo": gettext_lazy("Logo"),
    "organisation": gettext_lazy("Nom de l'organisation"),
    "lieu": gettext_lazy("Lieu"),
    "celebration": gettext_lazy("Célébration du jour"),
    "auteurs": gettext_lazy("Auteurs et cote des chants"),
}


class RepertoireForm(forms.ModelForm):
    garde = forms.MultipleChoiceField(
        label=gettext_lazy("Afficher"),
        choices=GARDE.items(),
        required=False,
        widget=Pastilles,
        help_text=gettext_lazy("Ce qui n'est pas coché disparaît de l'en-tête et du sommaire."),
    )

    class Meta:
        model = Instance
        fields = ["taille_pdf", "partitions_protegees", "feuille_chants", "feuille_paroles", "prevenir_brouillon", "chante_recemment_semaines", "bien_connu_fois", "entete_programme", "couverture_recueil"]
        widgets = {"entete_programme": forms.Textarea(attrs={"rows": 9}), "couverture_recueil": forms.Textarea(attrs={"rows": 18})}
        help_texts = {
            "entete_programme": gettext_lazy(
                "Une ligne par ligne du PDF. Variables : {logo}, {equipe}, {titre}, {celebration}, {date}, {lieu}, {langues}, {livret} "
                "(recueils cités). Une ligne dont une variable est vide disparaît. Vide : l'en-tête d'origine."
            ),
            "couverture_recueil": gettext_lazy(
                "Une ligne par ligne du PDF. Variables : {logo}, {equipe}, {titre}, {lieu}, {date}, {livret} "
                "(sous-titre du recueil, le nom du livret). Une ligne dont une variable est vide disparaît. Vide : la page d'origine."
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for nom in ("partitions_protegees", "feuille_paroles", "prevenir_brouillon"):
            self.fields[nom].label_suffix = ""
        self.initial["garde"] = [e for e in GARDE if e not in self.instance.garde_sans]
        self.initial["entete_programme"] = self.instance.entete_programme or entete_origine()
        self.initial["couverture_recueil"] = self.instance.couverture_recueil or couverture_origine()

    def clean_entete_programme(self):
        return self._modele("entete_programme", entete_origine(), VARIABLES)

    def clean_couverture_recueil(self):
        return self._modele("couverture_recueil", couverture_origine(), VARIABLES_COUVERTURE)

    def _modele(self, nom, origine, permises):
        modele = self.cleaned_data[nom].replace("\r\n", "\n").strip()
        if inconnues := entete_inconnues(modele, permises):
            raise ValidationError(_("Variable inconnue ou non permise ici : %s.") % ", ".join("{%s}" % n for n in inconnues))
        return "" if modele == origine else modele

    def save(self):
        self.instance.garde_sans = [e for e in GARDE if e not in self.cleaned_data["garde"]]
        return super().save()


class OrguesForm(forms.ModelForm):
    class Meta:
        model = Instance
        fields = ["orgue_direct", "orgue_direct_exterieurs", "orgue_public", "orgue_contact", "orgue_contact_public", "orgue_contact_affiche", "orgue_conflits", "orgue_avant", "orgue_apres", "delai_entretien"]
        widgets = {"orgue_conflits": PastilleUnique}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for nom in ("orgue_direct", "orgue_direct_exterieurs", "orgue_public", "orgue_contact_public", "orgue_contact_affiche"):
            self.fields[nom].label_suffix = ""


def _choix(cle, *noms):
    return list(zip(CHOIX[cle], noms))


class EmailsForm(forms.ModelForm):
    """Réglages visuels et pied de page, communs à tous les e-mails, puis un sujet et un texte par modèle d'orgue.
    Un modèle vidé, ou identique à l'origine : le modèle d'origine reste en vigueur."""

    accent = forms.ChoiceField(
        label=gettext_lazy("Couleur d'accent"), required=False, widget=PastilleUnique,
        choices=[("", gettext_lazy("Celle de l'instance")), *COULEURS],
        help_text=gettext_lazy("Filet, encadrés et bouton. La couleur du texte du bouton s'adapte pour rester lisible."),
    )
    fond = forms.ChoiceField(
        label=gettext_lazy("Fond"), widget=PastilleUnique,
        choices=_choix("fond", gettext_lazy("Gris clair"), gettext_lazy("Blanc"), gettext_lazy("Crème"), gettext_lazy("Bleu pâle")),
    )
    logo = forms.ChoiceField(
        label=gettext_lazy("Logo"), widget=PastilleUnique,
        choices=_choix("logo", gettext_lazy("À gauche"), gettext_lazy("Au centre"), gettext_lazy("Sans logo")),
    )
    logo_taille = forms.TypedChoiceField(
        label=gettext_lazy("Taille du logo"), widget=PastilleUnique, coerce=int,
        choices=_choix("logo_taille", gettext_lazy("Petit"), gettext_lazy("Moyen"), gettext_lazy("Grand"), gettext_lazy("Très grand")),
    )
    largeur = forms.TypedChoiceField(
        label=gettext_lazy("Largeur"), widget=PastilleUnique, coerce=int,
        choices=_choix("largeur", gettext_lazy("Étroite"), gettext_lazy("Réduite"), gettext_lazy("Normale"), gettext_lazy("Large")),
    )
    bouton = forms.ChoiceField(
        label=gettext_lazy("Bouton"), widget=PastilleUnique, choices=_choix("bouton", gettext_lazy("Plein"), gettext_lazy("Contour")),
        help_text=gettext_lazy("Les e-mails de compte (lien d'accès, mot de passe oublié, code) ont un bouton qui ouvre leur lien."),
    )
    arrondi = forms.BooleanField(label=gettext_lazy("Bouton aux coins arrondis"), required=False, label_suffix="")
    pied = forms.CharField(
        label=gettext_lazy("Texte du pied de page"), required=False, max_length=PIED_MAX, widget=forms.Textarea(attrs={"rows": 3}),
        help_text=gettext_lazy("Court, en texte simple. Vide : pas de pied de page."),
    )

    html = forms.CharField(
        label=gettext_lazy("HTML libre"), required=False, max_length=HTML_MAX, widget=forms.Textarea(attrs={"rows": 16, "spellcheck": "false"}),
        help_text=gettext_lazy("Vide : la mise en page ci-dessus. Le marqueur {contenu} (une seule fois) reçoit le texte de l'e-mail. Balises permises : tableaux, div, span, p, br, hr, a, b, strong, i, em, u, small, center, h1 à h4, listes ; styles en ligne ; aucune image, aucun script. Si le HTML est refusé à l'envoi, la mise en page ci-dessus est utilisée."),
    )

    class Meta:
        model = Instance
        fields = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        r = reglages(self.instance)
        self.initial |= {k: r[k] for k in ORIGINE if k not in ("liens", "etats")} | {"html": self.instance.mise_en_page.get("html", "")}
        self.initial |= {f"etat_{c}": r["etats"].get(c, "") for c in MODELES}
        for i in range(LIENS_MAX):
            lien = r["liens"][i] if i < len(r["liens"]) else {}
            self.fields[f"lien_{i}_libelle"] = forms.CharField(label=_("Libellé"), max_length=40, required=False, initial=lien.get("libelle"))
            self.fields[f"lien_{i}_url"] = forms.CharField(label=_("Adresse"), max_length=300, required=False, initial=lien.get("url"))
            self.fields[f"lien_{i}_image"] = forms.ModelChoiceField(
                ImageMediatheque.objects.all(), label=_("Image"), required=False, empty_label=_("Sans image"), initial=lien.get("image")
            )
        for cle in MODELES:
            a = action(self.instance, cle)
            self.fields[f"envoi_{cle}"] = forms.BooleanField(label=_("Envoyer cet e-mail"), required=False, initial=a["envoyer"], label_suffix="")
            if cle in CONFIRMABLES:
                self.fields[f"confirmation_{cle}"] = forms.BooleanField(
                    label=_("Demander une confirmation avant l'envoi"), required=False, initial=a["confirmer"], label_suffix="",
                    help_text=_("Une simple question, sans afficher le courrier."),
                )
        for cle, (titre, *_reste) in MODELES.items():
            self.fields[f"etat_{cle}"] = forms.ChoiceField(
                label=titre, required=False, choices=[("", _("Couleur d'accent")), (VERT, _("Vert")), (ORANGE, _("Orange")), (ROUGE, _("Rouge")), *COULEURS]
            )
            sujet, texte = actuel(cle, self.instance)
            self.fields[f"sujet_{cle}"] = forms.CharField(label=_("Sujet"), max_length=150, required=False, initial=sujet)
            self.fields[f"texte_{cle}"] = forms.CharField(
                label=_("Texte"), max_length=5000, required=False, initial=texte, widget=forms.Textarea(attrs={"rows": 14})
            )

    @property
    def etats(self):
        return [self[f"etat_{cle}"] for cle in MODELES]

    @property
    def liens(self):
        return [[self[f"lien_{i}_{c}"] for c in ("libelle", "url", "image")] for i in range(LIENS_MAX)]

    @property
    def groupes(self):
        """[(module, [bloc d'un e-mail])] : un groupe replié par module."""
        return [
            (module, [
                {
                    "cle": cle, "titre": MODELES[cle][0], "variables": permises(cle), "sujet": self[f"sujet_{cle}"], "texte": self[f"texte_{cle}"],
                    "envoi": self[f"envoi_{cle}"], "confirmation": self[f"confirmation_{cle}"] if cle in CONFIRMABLES else None,
                }
                for cle in cles
            ])
            for module, cles in GROUPES
        ]

    @property
    def envoi(self):
        return mail_configure()

    def clean(self):
        donnees = super().clean()
        self.modifies = {}
        liens = []
        for i in range(LIENS_MAX):
            libelle, url, image = (donnees.get(f"lien_{i}_{c}") for c in ("libelle", "url", "image"))
            if not (libelle or url or image):
                continue
            if not libelle:
                self.add_error(f"lien_{i}_libelle", _("Indiquez le libellé du lien."))
            elif not lien_valide(url):
                self.add_error(f"lien_{i}_url", _("Adresse attendue : https://…, http://… ou mailto:…"))
            else:
                liens.append({"libelle": libelle, "url": url, "image": image.pk if image else None})
        self.actions = {}
        for cle in MODELES:
            reglage = {"envoyer": False} if not donnees.get(f"envoi_{cle}") else {}
            if cle in CONFIRMABLES and donnees.get(f"confirmation_{cle}"):
                reglage["confirmer"] = True
            if reglage:
                self.actions[cle] = reglage
        visuel = {k: donnees.get(k, ORIGINE[k]) for k in ORIGINE if k not in ("liens", "etats")} | {"liens": liens}
        visuel["etats"] = {c: v for c in MODELES if (v := donnees.get(f"etat_{c}", "")) != ETATS.get(c, "")}
        if "html" in self.fields:  # le champ est retiré sans le droit : le HTML enregistré reste alors tel quel
            visuel["html"] = (donnees.get("html") or "").replace("\r\n", "\n").strip()
            for erreur in verifier_html(visuel["html"]) if visuel["html"] else []:
                self.add_error("html", erreur)
        else:
            visuel["html"] = self.instance.mise_en_page.get("html", "")
        visuel["pied"] = visuel["pied"].replace("\r\n", "\n").strip()
        self.mise_en_page = {k: v for k, v in visuel.items() if v != ORIGINE[k]}
        for cle, (_titre, sujet, texte, _v) in MODELES.items():
            for champ, origine in (("sujet", str(sujet)), ("texte", str(texte))):
                valeur = (donnees.get(f"{champ}_{cle}") or "").replace("\r\n", "\n").strip()
                if not valeur or valeur == origine.strip():
                    continue
                if inconnues := variables_inconnues(cle, valeur):
                    self.add_error(f"{champ}_{cle}", _("Variable inconnue ou non permise ici : %s.") % ", ".join("{%s}" % n for n in inconnues))
                self.modifies.setdefault(cle, {})[champ] = valeur
        return donnees

    def save(self, commit=True):
        self.instance.emails = self.modifies
        self.instance.mise_en_page = self.mise_en_page
        self.instance.actions_email = self.actions
        return super().save(commit)


class ImageForm(forms.ModelForm):
    """Image de la médiathèque : le contenu fait foi (ni SVG, ni faux PNG), réécrite en PNG réduit."""

    MAX, COTE, REDUITE = 2 * 1024 * 1024, 4000, 600  # octets, pixels, pixels

    class Meta:
        model = ImageMediatheque
        fields = ["nom", "fichier", "alt"]
        widgets = {"fichier": forms.FileInput(attrs={"accept": "image/png,image/jpeg,image/gif"})}
        help_texts = {"fichier": gettext_lazy("PNG, JPEG ou GIF, 2 Mo au plus, 4000 pixels au plus. Elle est réduite à 600 pixels.")}

    def clean_fichier(self):
        fichier = self.cleaned_data["fichier"]
        if fichier.size > self.MAX:
            raise ValidationError(_("Cette image dépasse 2 Mo. Réduisez-la puis recommencez."))
        sortie, trop = BytesIO(), False
        try:
            with Image.open(fichier, formats=["PNG", "JPEG", "GIF"]) as image:
                trop = max(image.size) > self.COTE
                if not trop:
                    image = image.convert("RGBA")
                    image.thumbnail((self.REDUITE, self.REDUITE))
                    image.save(sortie, "PNG", optimize=True)  # rien d'autre que les pixels n'est gardé
        except Exception:  # Pillow laisse passer des erreurs de toutes sortes sur un fichier abîmé ou piégé
            raise ValidationError(_("Ce format n'est pas accepté. Choisissez une image PNG, JPEG ou GIF."))
        if trop:
            raise ValidationError(_("Cette image dépasse %d pixels. Réduisez-la puis recommencez.") % self.COTE)
        return ContentFile(sortie.getvalue(), f"image-{get_random_string(8)}.png")


class DonneesForm(forms.ModelForm):
    """Une durée en mois par règle déclarée dans `socle.donnees` : un lot qui en ajoute une la voit ici sans rien d'autre."""

    class Meta:
        model = Instance
        fields = ["alertes_donnees", "dpo_contact", "accord_public", "accord_comptes", "mentions_texte", "donnees_texte", "cookies_texte"]
        widgets = {c: forms.Textarea(attrs={"rows": 8}) for c in ("mentions_texte", "donnees_texte", "cookies_texte")}
        help_texts = {c: gettext_lazy("Mise en forme Markdown (aide-mémoire ci-dessus). Vide : texte par défaut. Dans la page « Données personnelles », les durées de conservation sont toujours ajoutées d'après les durées ci-dessus.") for c in ("mentions_texte", "donnees_texte", "cookies_texte")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["alertes_donnees"].label_suffix = ""
        donnees.charger()
        # Les anciens offices en tête : c'est la durée que l'on veut le plus souvent allonger.
        for cle, (libelle, defaut, titre) in sorted(donnees.REGLES.items(), key=lambda r: r[0] != "office_ancien"):
            champ = self.fields[f"duree_{cle}"] = forms.IntegerField(
                label=titre or str(libelle).split(":")[0].strip(), min_value=0, max_value=120, initial=donnees.mois(self.instance, cle),
                help_text=gettext_lazy("En mois ; 0 : ne jamais effacer. Proposé : %(n)s.") % {"n": defaut},
            )
            champ.detail = libelle

    def save(self, commit=True):
        durees = {c: self.cleaned_data[f"duree_{c}"] for c in donnees.REGLES}
        if durees != {c: donnees.mois(self.instance, c) for c in donnees.REGLES}:
            self.instance.apercu_valide_le = None  # de nouvelles durées demandent un nouvel aperçu
        # L'assistant de configuration n'affiche que certains champs : sans question sur les durées, rien n'est « réglé ».
        if any(c.startswith("duree_") for c in getattr(self, "affiches", self.fields)):
            self.instance.durees_donnees = durees
        return super().save(commit)


# Rubriques des réglages : titre, droit, formulaire.
RUBRIQUES = {
    "identite": (gettext_lazy("Identité"), "socle.regler_identite", IdentiteForm),
    "general": (gettext_lazy("Langue et calendrier"), "socle.modifier_instance", GeneralForm),
    "personnes": (gettext_lazy("Personnes et confirmations"), "socle.modifier_instance", PersonnesForm),
    "planning": (gettext_lazy("Planning"), "socle.regler_planning", PlanningForm),
    "repertoire": (gettext_lazy("Répertoire"), "socle.regler_repertoire", RepertoireForm),
    "orgues": (gettext_lazy("Orgues"), "socle.regler_orgues", OrguesForm),
    "emails": (gettext_lazy("E-mails"), "socle.modifier_instance", EmailsForm),
    "donnees": (gettext_lazy("Données personnelles"), "socle.modifier_instance", DonneesForm),
    "securite": (gettext_lazy("Sécurité"), "socle.modifier_instance", SecuriteForm),
    "journal": (gettext_lazy("Journal et débogage"), "socle.modifier_instance", JournalForm),
    "versions": (gettext_lazy("Nouvelles versions"), "socle.modifier_instance", VersionsForm),
}

DESCRIPTIONS = {
    "identite": gettext_lazy("Nom, logo, icône, menu, page de connexion et couleur."),
    "general": gettext_lazy("Langue, fuseau horaire, début de semaine, langues des offices, lectures AELF."),
    "personnes": gettext_lazy("Tri des noms, e-mails à plusieurs, confirmations avant d'agir."),
    "planning": gettext_lazy("Affectations, charge, urgences, rappels et extérieurs."),
    "repertoire": gettext_lazy("Partitions, programmes, PDF et pages de garde."),
    "orgues": gettext_lazy("Réservations, contact et entretien des orgues."),
    "emails": gettext_lazy("Mise en page, pied de page et textes des e-mails."),
    "donnees": gettext_lazy("Durées de conservation, mentions légales, cookies et accords."),
    "securite": gettext_lazy("Double authentification."),
    "journal": gettext_lazy("Niveau et conservation du journal, copie de débogage des e-mails."),
    "versions": gettext_lazy("Recherche de mises à jour et canal suivi."),
}


# Mots cachés de la recherche des réglages, par carte (nom d'adresse) et par champ (nom, ou préfixe d'un champ répété).
MOTS_CLES = {
    "reglages_verifications": gettext_lazy("état santé diagnostic alerte avertissement contrôle test résumé tableau de bord"),
    "assistant": gettext_lazy("installation démarrage configuration initiale guide questions recommencer"),
    "reglages_identite": gettext_lazy("apparence thème personnalisation image marque établissement paroisse charte"),
    "reglages_general": gettext_lazy("traduction heure date région pays liturgie"),
    "reglages_personnes": gettext_lazy("utilisateurs comptes annuaire ordre alphabétique validation"),
    "reglages_planning": gettext_lazy("offices équipe attribution proposition volontaire inscription disponibilité"),
    "reglages_repertoire": gettext_lazy("chants recueils impression livret feuille de messe"),
    "reglages_orgues": gettext_lazy("instruments organiste location salle accord facteur maintenance"),
    "reglages_emails": gettext_lazy("courriel mail message modèle notification signature apparence"),
    "reglages_donnees": gettext_lazy("rgpd vie privée confidentialité effacement anonymisation consentement"),
    "reglages_securite": gettext_lazy("connexion mot de passe 2fa a2f code protection"),
    "reglages_journal": gettext_lazy("logs historique traces débogage suivi"),
    "reglages_versions": gettext_lazy("mise à jour actualisation nouveauté bêta stable"),
    "reglages_serveur_email": gettext_lazy("smtp courriel mail envoi port identifiant mot de passe"),
    "reglages_sauvegardes": gettext_lazy("backup copie restauration récupération archive"),
    "reglages_experimental": gettext_lazy("mcp intelligence artificielle ia assistant bêta essai connecteur"),
    "service": gettext_lazy("nom de l'équipe groupe chorale titre application"),
    "nom": gettext_lazy("établissement paroisse sanctuaire organisation titre"),
    "logo": gettext_lazy("image emblème blason écusson"),
    "logo_fond": gettext_lazy("image emblème arrière-plan clair sombre pastille"),
    "favicon": gettext_lazy("icône onglet navigateur raccourci image"),
    "entete": gettext_lazy("menu barre titre haut de page bandeau"),
    "entete_centre": gettext_lazy("menu barre titre alignement centré"),
    "connexion_entete": gettext_lazy("page de connexion accueil login titre"),
    "connexion_centre": gettext_lazy("page de connexion login alignement centré"),
    "couleur": gettext_lazy("thème teinte accent apparence palette"),
    "langue": gettext_lazy("traduction français anglais interface"),
    "fuseau": gettext_lazy("heure timezone région décalage"),
    "debut_semaine": gettext_lazy("lundi dimanche calendrier agenda"),
    "langues_offices": gettext_lazy("multilingue traduction célébration latin"),
    "langue_unique": gettext_lazy("monolingue célébration latin"),
    "zone_aelf": gettext_lazy("lectures liturgie pays diocèse calendrier liturgique"),
    "aelf_auto": gettext_lazy("lectures liturgie importation automatique psaume évangile"),
    "tri_personnes": gettext_lazy("ordre alphabétique prénom nom liste classement"),
    "ecrire_champ": gettext_lazy("courriel mail destinataires cci copie cachée envoi groupé messagerie"),
    "ecrire_copie": gettext_lazy("courriel mail destinataire cc copie envoi groupé messagerie"),
    "confirmations": gettext_lazy("fenêtre popup validation alerte demander avant supprimer"),
    "mode_affectation": gettext_lazy("attribution proposition volontaire inscription désigner confirmer accepter refuser rôle"),
    "double_poste": gettext_lazy("cumul deux rôles fonctions même office conflit"),
    "charge_semaine": gettext_lazy("limite maximum quota fatigue hebdomadaire"),
    "charge_mois": gettext_lazy("limite maximum quota fatigue mensuelle"),
    "charge_annee": gettext_lazy("limite maximum quota fatigue annuelle"),
    "charge_exceptions": gettext_lazy("limite dépassement dispense quota"),
    "menu_colore": gettext_lazy("barre latérale couleur thème teinte"),
    "repos_heures": gettext_lazy("limite pause intervalle entre deux services fatigue"),
    "services_jour": gettext_lazy("limite maximum quota fatigue quotidienne"),
    "services_semaine": gettext_lazy("limite maximum quota fatigue hebdomadaire"),
    "jours_repos": gettext_lazy("limite congé pause minimum fatigue"),
    "delai_vacants": gettext_lazy("alerte avertir postes vides à pourvoir"),
    "delai_brouillons": gettext_lazy("alerte avertir offices non publiés"),
    "delai_reponses": gettext_lazy("alerte relance sans réponse confirmation"),
    "rappels": gettext_lazy("notification courriel avant office alerte"),
    "recap_jour": gettext_lazy("récapitulatif hebdomadaire résumé courriel semaine"),
    "validite_liens": gettext_lazy("expiration durée lien e-mail répondre accepter"),
    "exterieurs_se_proposent": gettext_lazy("invité bénévole volontaire inscription proposition"),
    "mineurs_nominatifs": gettext_lazy("enfant jeune nom protection affichage publication"),
    "mineurs_desaffecter": gettext_lazy("enfant jeune autorisation parentale retirer attribution"),
    "taille_pdf": gettext_lazy("poids limite maximum fichier téléversement envoi"),
    "partitions_protegees": gettext_lazy("droits d'auteur téléchargement accès copie"),
    "feuille_chants": gettext_lazy("impression programme livret messe assemblée"),
    "feuille_paroles": gettext_lazy("impression programme texte livret assemblée"),
    "prevenir_brouillon": gettext_lazy("notification avertir publication programme non publié"),
    "chante_recemment_semaines": gettext_lazy("répétition fréquence historique proposition"),
    "bien_connu_fois": gettext_lazy("fréquence historique assemblée habitude proposition"),
    "entete_programme": gettext_lazy("pdf impression titre haut de page"),
    "couverture_recueil": gettext_lazy("pdf impression page de titre"),
    "garde": gettext_lazy("page de garde pdf couverture impression"),
    "orgue_direct": gettext_lazy("réservation automatique sans validation approbation"),
    "orgue_direct_exterieurs": gettext_lazy("réservation invité automatique sans validation"),
    "orgue_public": gettext_lazy("réservation en ligne sans compte visiteur demande"),
    "orgue_contact": gettext_lazy("courriel mail responsable téléphone"),
    "orgue_contact_public": gettext_lazy("coordonnées visiteur affichage responsable"),
    "orgue_contact_affiche": gettext_lazy("coordonnées affichage responsable"),
    "orgue_conflits": gettext_lazy("chevauchement double réservation occupé"),
    "orgue_avant": gettext_lazy("marge occupation préparation office"),
    "orgue_apres": gettext_lazy("marge occupation rangement office"),
    "delai_entretien": gettext_lazy("accord maintenance réparation facteur rappel"),
    "accent": gettext_lazy("couleur thème apparence"),
    "fond": gettext_lazy("couleur arrière-plan apparence"),
    "logo_taille": gettext_lazy("image dimension apparence"),
    "largeur": gettext_lazy("dimension mise en page apparence"),
    "bouton": gettext_lazy("couleur apparence lien"),
    "arrondi": gettext_lazy("bouton forme apparence"),
    "pied": gettext_lazy("signature bas de page mention"),
    "html": gettext_lazy("code personnalisé mise en forme avancé"),
    "lien": gettext_lazy("pied de page url site internet réseaux sociaux"),
    "envoi": gettext_lazy("activer désactiver notification courriel mail"),
    "confirmation": gettext_lazy("demander avant envoi validation courriel mail"),
    "etat": gettext_lazy("couleur statut réservation acceptée refusée"),
    "sujet": gettext_lazy("objet titre courriel mail message"),
    "texte": gettext_lazy("contenu corps courriel mail message modèle"),
    "alertes_donnees": gettext_lazy("rgpd notification avertir effacement rappel"),
    "dpo_contact": gettext_lazy("rgpd délégué à la protection des données responsable"),
    "accord_public": gettext_lazy("rgpd consentement formulaire public visiteur case à cocher"),
    "accord_comptes": gettext_lazy("rgpd consentement utilisateurs charte conditions"),
    "mentions_texte": gettext_lazy("légales juridique éditeur hébergeur"),
    "donnees_texte": gettext_lazy("rgpd politique de confidentialité vie privée"),
    "cookies_texte": gettext_lazy("traceurs politique consentement"),
    "duree": gettext_lazy("rgpd conservation effacement automatique anonymisation délai archive"),
    "double_auth": gettext_lazy("2fa a2f authentification à deux facteurs code connexion mot de passe"),
    "journal_niveau": gettext_lazy("logs détail verbosité débogage"),
    "journal_info": gettext_lazy("logs conservation durée purge effacement"),
    "journal_warning": gettext_lazy("logs conservation durée purge effacement avertissement"),
    "journal_critical": gettext_lazy("logs conservation durée purge effacement erreur critique"),
    "journal_debug": gettext_lazy("logs conservation durée purge effacement"),
    "copie_debug": gettext_lazy("courriel mail bcc copie cachée test diagnostic"),
    "verifier_version": gettext_lazy("mise à jour automatique actualisation nouveauté"),
    "canal_versions": gettext_lazy("mise à jour bêta alpha stable préversion"),
    # serveur d'e-mails
    "hote": gettext_lazy("smtp courriel mail adresse hébergeur"),
    "port": gettext_lazy("smtp tls ssl chiffrement"),
    "identifiant": gettext_lazy("smtp utilisateur login compte"),
    "mot_de_passe": gettext_lazy("smtp secret connexion"),
    "effacer_mot_de_passe": gettext_lazy("smtp secret supprimer"),
    "expediteur": gettext_lazy("from adresse de l'envoyeur courriel mail"),
    "autorite": gettext_lazy("tls ssl certificat pem sécurité"),
}


# Dans les deux formulaires suivants, un champ `disabled` garde sa valeur en base quoi que le
# navigateur envoie : c'est ce qui empêche de donner ou de retirer un droit qu'on n'a pas.


class ModeleForm(forms.ModelForm):
    class Meta:
        model = Group
        fields = ["name"]
        labels = {"name": gettext_lazy("Nom")}

    def __init__(self, *args, acteur, **kwargs):
        super().__init__(*args, **kwargs)
        miens = acteur.get_all_permissions()
        actuels = set(self.instance.permissions.all()) if self.instance.pk else set()
        self.permissions = {f"droit_{p.pk}": p for p in catalogue()}
        for nom, permission in self.permissions.items():
            self.fields[nom] = forms.BooleanField(
                label=_(permission.name),
                label_suffix="",
                required=False,
                initial=permission in actuels,
                disabled=code(permission) not in miens,
            )
        # Le module des fonctions est chargé à la demande : le socle ne dépend pas de lui au démarrage.
        from planning.forms import CompetencesInput

        self.fields["fonctions"] = forms.ModelMultipleChoiceField(
            apps.get_model("planning", "Fonction").objects.all(),
            label=_("Fonctions données"),
            help_text=_("Les comptes qui ont ce modèle ont aussi ces fonctions, sans quoi ils ne peuvent pas se proposer."),
            required=False,
            widget=CompetencesInput,
            initial=self.instance.fonctions.all() if self.instance.pk else [],
        )

    def categories(self):
        return par_categorie((p, self[nom]) for nom, p in self.permissions.items())

    def _save_m2m(self):
        super()._save_m2m()
        self.instance.fonctions.set(self.cleaned_data["fonctions"])
        self.instance.permissions.set([p for nom, p in self.permissions.items() if self.cleaned_data[nom]])

    def detail(self):
        return ", ".join(
            f"{'+' if self.cleaned_data[nom] else '−'} {self.fields[nom].label}"
            for nom in self.changed_data
            if nom in self.permissions
        ) + (_(" ; fonctions : %s") % ", ".join(map(str, self.cleaned_data["fonctions"])) if "fonctions" in self.changed_data else "")


class DroitsForm(forms.Form):
    def __init__(self, *args, cible, acteur, **kwargs):
        super().__init__(*args, **kwargs)
        self.cible = cible
        miens = acteur.get_all_permissions()
        self.fields["administrateur"] = forms.BooleanField(
            label=_("Administrateur : tous les droits"),
            required=False,
            initial=cible.is_superuser,
            disabled=not acteur.is_superuser,  # désactivé : la valeur postée est ignorée
            help_text=_("Seul un administrateur peut en nommer un autre. Les droits ci-dessous ne comptent plus pour lui."),
        )
        groupes = set(cible.groups.all())
        propres = set(cible.user_permissions.all())
        self.modeles, self.permissions = {}, {}
        for groupe in Group.objects.order_by("name").prefetch_related("permissions__content_type"):
            nom = f"modele_{groupe.pk}"
            self.modeles[nom] = groupe
            self.fields[nom] = forms.BooleanField(
                label=groupe.name,
                required=False,
                initial=groupe in groupes,
                disabled=not {code(p) for p in groupe.permissions.all()} <= miens,
            )
        for permission in catalogue():
            nom = f"droit_{permission.pk}"
            self.permissions[nom] = permission
            self.fields[nom] = forms.BooleanField(
                label=_(permission.name), required=False, initial=permission in propres, disabled=code(permission) not in miens
            )

    def clean(self):
        if "administrateur" in self.changed_data and not self.cleaned_data["administrateur"] and dernier_administrateur(self.cible):
            raise ValidationError(_("Il faut au moins un administrateur actif : nommez-en un autre avant de retirer celui-ci."))
        return super().clean()

    def champs_modeles(self):
        return [(self[nom], groupe.pk) for nom, groupe in self.modeles.items()]

    def categories(self):
        """Chaque droit avec les modèles qui le donnent, pour cocher ses droits en choisissant un modèle."""
        donnes = {g.pk: set(g.permissions.all()) for g in self.modeles.values()}
        return par_categorie(
            (p, {"champ": self[nom], "modeles": " ".join(str(pk) for pk, permissions in donnes.items() if p in permissions)})
            for nom, p in self.permissions.items()
        )

    def save(self):
        valeurs = self.cleaned_data
        if "administrateur" in self.changed_data:
            self.cible.is_superuser = valeurs["administrateur"]
            self.cible.save(update_fields=["is_superuser"])
        self.cible.groups.set([g for nom, g in self.modeles.items() if valeurs[nom]])
        self.cible.user_permissions.set([p for nom, p in self.permissions.items() if valeurs[nom]])  # après les modèles, qui copient les leurs

    def detail(self):
        textes = {True: _("oui"), False: _("non")}
        return ", ".join(f"{self.fields[nom].label} : {textes[self.cleaned_data[nom]]}" for nom in self.changed_data)


class ServeurEmailForm(forms.Form):
    """Serveur d'envoi des e-mails. Valide, `reglage` porte la saisie : `enregistrer()` la garde, sinon elle sert aux essais."""

    CHAMPS = ("hote", "port", "identifiant", "expediteur", "autorite")

    hote = forms.CharField(label=gettext_lazy("Serveur"), max_length=255, required=False, help_text=gettext_lazy("Par exemple smtp.exemple.org. Vide : aucun e-mail ne part."))
    port = forms.IntegerField(label=gettext_lazy("Port"), min_value=1, max_value=65535, help_text=gettext_lazy("587 en général ; 465 pour une connexion chiffrée d'emblée."))
    identifiant = forms.CharField(label=gettext_lazy("Identifiant"), max_length=320, required=False)
    mot_de_passe = forms.CharField(
        label=gettext_lazy("Mot de passe du serveur d'e-mails"), required=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=gettext_lazy("Jamais réaffiché. Vide : garder celui enregistré, si le serveur et le port ne changent pas."),
    )
    effacer_mot_de_passe = forms.BooleanField(label=gettext_lazy("Effacer le mot de passe enregistré"), required=False)
    expediteur = forms.CharField(
        label=gettext_lazy("Expéditeur"), max_length=320, required=False,
        help_text=gettext_lazy("Une adresse, ou « Nom <adresse> ». Vide : l'identifiant."),
    )
    autorite = forms.CharField(
        label=gettext_lazy("Certificat d'autorité"), max_length=30000, required=False, widget=forms.Textarea(attrs={"rows": 4, "spellcheck": "false", "autocomplete": "off"}),
        help_text=gettext_lazy("Seulement si une autorité interne a émis le certificat du serveur : collez celui de l'autorité, au format PEM. Il s'ajoute aux autorités habituelles, pour les e-mails seulement. La connexion est alors toujours chiffrée, même sans identifiant. Vide : aucun."),
    )

    def __init__(self, *args, reglage, **kwargs):
        initial = {c: getattr(reglage, c) for c in self.CHAMPS}
        super().__init__(*args, initial=initial, **kwargs)
        self.reglage = reglage
        if not reglage.mot_de_passe:
            del self.fields["effacer_mot_de_passe"]

    def clean_autorite(self):
        texte = self.cleaned_data["autorite"]
        if not texte:
            return ""
        if "PRIVATE KEY" in texte:
            raise ValidationError(_("Ce texte contient une clé privée : ne collez que le certificat de l'autorité."))
        try:
            certificats = x509.load_pem_x509_certificates(texte.encode())
        except (ValueError, x509.InvalidVersion):
            raise ValidationError(_("Collez un certificat au format PEM, de « -----BEGIN CERTIFICATE----- » à « -----END CERTIFICATE----- »."))
        return "".join(c.public_bytes(Encoding.PEM).decode() for c in certificats)  # sans le texte autour

    def clean_hote(self):
        hote = self.cleaned_data["hote"].strip()
        if any(c.isspace() for c in hote):
            raise ValidationError(_("Le nom du serveur ne contient pas d'espace."))
        return hote

    def clean_expediteur(self):
        texte = self.cleaned_data["expediteur"].strip()
        if not texte:
            return ""
        adresses = getaddresses([texte])
        try:
            if "\n" in texte or "\r" in texte or len(adresses) != 1:
                raise ValidationError("")
            validate_email(adresses[0][1])
        except ValidationError:
            raise ValidationError(_("Indiquez une seule adresse, ou « Nom <adresse> »."))
        return texte

    def clean(self):
        donnees, reglage = super().clean(), self.reglage
        if self.errors:
            return donnees
        secret, effacer = donnees["mot_de_passe"], donnees.get("effacer_mot_de_passe")
        # Un mot de passe enregistré ne part jamais vers un autre serveur.
        autre = (donnees["hote"], donnees["port"]) != (reglage.hote, reglage.port)
        if reglage.mot_de_passe and autre and donnees["hote"] and not (secret or effacer):
            raise ValidationError(_("Le serveur ou le port a changé : ressaisissez le mot de passe, ou effacez-le."))
        if effacer or not donnees["hote"]:
            reglage.mot_de_passe = ""
        elif secret:
            reglage.definir_mot_de_passe(secret)
        for champ in self.CHAMPS:
            setattr(reglage, champ, donnees[champ])
        return donnees

    def enregistrer(self):
        self.reglage.save()
        return self.reglage
