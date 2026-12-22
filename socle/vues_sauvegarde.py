"""Réglages › Sauvegardes, réservés aux administrateurs : parcours de configuration, état, phrase secrète."""

import secrets
import time
from functools import wraps
from urllib.parse import quote, unquote, urlsplit

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from . import dropbox, google, nextcloud, sauvegarde
from .chiffrement import chiffrer
from .droits import journaliser
from .models import EmplacementSauvegarde, Journal, ReglageSauvegarde
from .views import onglets_reglages
from .vues_double_auth import MotDePasseForm

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # sans i, l, o, 0, 1 : la phrase se recopie à la main

ETAT_NEUF = {"reussie_le": None, "echec_le": None, "echec": "", "a_vider": False}  # autre dossier : l'état de l'ancien n'y vaut rien
ATTENTE = "connexion_sauvegarde"  # clé de session : la demande de connexion en cours, jamais montrée
DOSSIER = "lmp-backup"
SERVICES = {"nextcloud": nextcloud, "dropbox": dropbox, "google": google}  # ceux où l'administrateur autorise l'application sur leur page


def partage():
    return _("Ce dossier contient déjà des sauvegardes, ou une autre installation de l'application l'a choisi. Si deux installations s'en servent, chacune effacera les sauvegardes de l'autre : choisissez alors un autre dossier. S'il s'agit du vôtre (réinstallation, par exemple), cochez la case et validez de nouveau.")


class DossierField(forms.CharField):
    """Nom de dossier, sous-dossiers permis, sans les barres du début et de la fin."""

    def __init__(self, **kwargs):
        kwargs.setdefault("label", gettext_lazy("Dossier des sauvegardes"))
        kwargs.setdefault("help_text", gettext_lazy("Créé s'il n'existe pas. Pour un sous-dossier, séparez par « / » : musique/sauvegardes. Un dossier par installation."))
        super().__init__(max_length=100, **kwargs)

    def clean(self, value):
        morceaux = [m.strip() for m in super().clean(value).strip().strip("/").split("/")]
        if any(m in ("", ".", "..") or not m.isprintable() or set(m) & set('\\:*?"<>|') for m in morceaux):
            raise forms.ValidationError(_('Nom de dossier refusé. Évitez les caractères \\ : * ? " < > |, les barres doublées et les noms « . » ou « .. ». Par exemple : lmp-backup.'))
        dossier = "/".join(morceaux)
        if len(quote(dossier)) > 300:
            raise forms.ValidationError(_("Nom de dossier trop long : raccourcissez-le."))
        return dossier


class EmplacementForm(MotDePasseForm):
    """Ajoute ou modifie un emplacement, après un essai réussi. Tel quel : le dossier du serveur, sans rien à saisir pour la connexion."""

    conservation_jours = forms.IntegerField(
        label=gettext_lazy("Conservation (jours)"), min_value=0, max_value=3650,
        help_text=gettext_lazy("Les sauvegardes plus anciennes sont effacées de cet emplacement. 0 : tout garder."),
    )
    attente = None  # demande de connexion au service, voir AutorisationForm
    field_order = ["url", "identifiant", "mot_de_passe_destination", "conservation_jours", "mot_de_passe"]

    def __init__(self, *args, emplacement, **kwargs):
        self.actuel = emplacement
        initial = {n: getattr(emplacement, n) for n in ("url", "identifiant", "conservation_jours")}
        super().__init__(*args, initial=initial, **kwargs)

    def connexion(self, donnees):
        """Valeurs à enregistrer pour joindre l'emplacement."""
        return {}

    def clean(self):
        donnees = super().clean()
        if self.errors:  # aucun essai réseau tant que la saisie ou le mot de passe du compte est refusé
            return donnees
        self.valeurs = {"conservation_jours": donnees["conservation_jours"]} | self.connexion(donnees)
        essai = EmplacementSauvegarde(mode=self.actuel.mode, **{"mot_de_passe": self.actuel.mot_de_passe} | self.valeurs)
        try:
            sauvegarde.verifier_destination(essai)
            # Seulement pour un autre dossier que celui déjà utilisé, sur un autre serveur que celui-ci.
            # WebDAV et pCloud : la même adresse avec un autre compte peut être un autre dossier.
            autre = essai.url.rstrip("/") != self.actuel.url.rstrip("/") or essai.mode in ("webdav", "pcloud") and essai.identifiant != self.actuel.identifiant
            occupe = essai.mode != "local" and autre and not donnees["partager"] and sauvegarde.occupe(essai)
        except sauvegarde.ErreurSauvegarde as e:
            raise forms.ValidationError(_("L'essai a échoué, rien n'a été enregistré : %s") % e)
        if occupe:
            self.fields["partager"].widget = forms.CheckboxInput()
            raise forms.ValidationError(partage())
        return donnees

    def enregistrer(self):
        emplacement, _cree = EmplacementSauvegarde.objects.update_or_create(mode=self.actuel.mode, defaults=self.valeurs)
        sauvegarde.marquer(emplacement)


class DistantForm(EmplacementForm):
    """Sur un autre serveur : la case de partage ne se montre que si le dossier choisi est déjà utilisé."""

    partager = forms.BooleanField(label=gettext_lazy("Utiliser quand même ce dossier déjà utilisé"), required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.data.get("partager") == "on":
            self.fields["partager"].widget = forms.CheckboxInput()


class WebDAVForm(DistantForm):
    champs = ("url", "identifiant")  # où et avec quel compte : le secret enregistré ne vaut que pour eux
    garder = gettext_lazy("Laissez vide pour garder celui enregistré, si l'adresse et l'identifiant ne changent pas.")
    ressaisir = gettext_lazy("L'adresse, le dossier ou l'identifiant a changé : saisissez aussi le mot de passe du stockage en ligne.")
    field_order = ["url", "identifiant", "mot_de_passe_destination", "conservation_jours", "partager", "mot_de_passe"]
    url = forms.URLField(label=gettext_lazy("Adresse du dossier (https)"), max_length=500, assume_scheme="https",
                         help_text=gettext_lazy("Le dossier doit déjà exister."))
    identifiant = forms.CharField(label=gettext_lazy("Identifiant du compte WebDAV"), max_length=200)
    mot_de_passe_destination = forms.CharField(
        label=gettext_lazy("Mot de passe du compte WebDAV"), widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.actuel.mot_de_passe:
            champ = self.fields["mot_de_passe_destination"]
            champ.required = False
            champ.help_text = self.garder

    def connexion(self, donnees):
        valeurs = {n: donnees[n] for n in self.champs}
        meme = all(getattr(self.actuel, n) == v for n, v in valeurs.items())
        if secret := donnees["mot_de_passe_destination"]:
            valeurs["mot_de_passe"] = chiffrer(secret)
        elif not meme:  # un mot de passe enregistré ne part jamais vers une autre adresse
            raise forms.ValidationError(self.ressaisir)
        if valeurs["url"].rstrip("/") != self.actuel.url.rstrip("/"):
            valeurs |= ETAT_NEUF
        elif not meme:  # même dossier : seul l'échec, dû peut-être à l'ancien accès, est oublié
            valeurs |= {"echec_le": None, "echec": ""}
        return valeurs


class SimplifieForm(WebDAVForm):
    """WebDAV d'un service connu : l'adresse se déduit de quelques champs."""

    url = None
    dossier = DossierField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        parties = urlsplit(self.actuel.url)
        self.initial["dossier"] = unquote(parties.path.strip("/")) or DOSSIER
        if parties.hostname:
            self.initial |= self.depuis(parties.hostname)

    def connexion(self, donnees):
        return super().connexion(donnees | {"url": f"https://{self.hote(donnees)}/{quote(donnees['dossier'])}"})


class KDriveForm(SimplifieForm):
    numero = forms.RegexField(
        r"^[0-9]{1,20}\Z", label=gettext_lazy("Numéro de votre kDrive"),
        help_text=gettext_lazy("Ouvrez kDrive dans le navigateur : c'est le nombre qui suit « /drive/ » dans la barre d'adresse."),
        error_messages={"invalid": gettext_lazy("Saisissez seulement le numéro, en chiffres.")},
    )
    identifiant = forms.EmailField(label=gettext_lazy("E-mail de votre compte Infomaniak"), max_length=200)
    mot_de_passe_destination = forms.CharField(
        label=gettext_lazy("Mot de passe d'application Infomaniak"), widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    field_order = ["numero", "dossier", "identifiant", "mot_de_passe_destination", "conservation_jours", "partager", "mot_de_passe"]

    def depuis(self, hote):
        return {"numero": hote.partition(".")[0]}

    def hote(self, donnees):
        return f"{donnees['numero']}.connect.kdrive.infomaniak.com"


class PCloudForm(SimplifieForm):
    region = forms.ChoiceField(
        label=gettext_lazy("Région de votre compte pCloud"),
        choices=[("ewebdav.pcloud.com", gettext_lazy("Europe")), ("webdav.pcloud.com", gettext_lazy("États-Unis"))],
    )
    identifiant = forms.EmailField(label=gettext_lazy("E-mail de votre compte pCloud"), max_length=200)
    mot_de_passe_destination = forms.CharField(
        label=gettext_lazy("Mot de passe de votre compte pCloud"), widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    field_order = ["region", "dossier", "identifiant", "mot_de_passe_destination", "conservation_jours", "partager", "mot_de_passe"]

    def depuis(self, hote):
        return {"region": hote}

    def hote(self, donnees):
        return donnees["region"]


class S3Form(WebDAVForm):
    """`url` réunit l'adresse du service, l'espace et le dossier."""

    champs = ("url", "region", "identifiant")
    garder = gettext_lazy("Laissez vide pour garder celle enregistrée, si rien d'autre que la conservation ne change.")
    ressaisir = gettext_lazy("L'adresse, la région, l'espace, le dossier ou la clé d'accès a changé : saisissez aussi la clé secrète S3.")
    url = None
    service = forms.URLField(label=gettext_lazy("Adresse du service (https)"), max_length=120, assume_scheme="https",
                             help_text=gettext_lazy("Donnée par votre fournisseur (« endpoint »), sans le nom de l'espace. Par exemple https://s3.gra.io.cloud.ovh.net ou https://s3.fr-par.scw.cloud."))
    region = forms.RegexField(r"^[A-Za-z0-9-]{1,50}\Z", label=gettext_lazy("Région"), help_text=gettext_lazy("Par exemple gra ou fr-par."),
                              error_messages={"invalid": gettext_lazy("Saisissez le code de la région : lettres sans accent, chiffres et tirets.")})
    espace = forms.RegexField(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,62}\Z", label=gettext_lazy("Nom de l'espace (« bucket »)"),
                              help_text=gettext_lazy("Il doit déjà exister. Gardez-le privé."),
                              error_messages={"invalid": gettext_lazy("Nom refusé : 3 à 63 lettres sans accent, chiffres, points ou tirets, sans « / ».")})
    dossier = DossierField(help_text=gettext_lazy("Pour un sous-dossier, séparez par « / » : musique/sauvegardes. Un dossier par installation."))
    identifiant = forms.RegexField(r"^[A-Za-z0-9._+=@-]{1,200}\Z", label=gettext_lazy("Clé d'accès S3 (« access key »)"),
                                   error_messages={"invalid": gettext_lazy("Clé d'accès refusée : recopiez-la telle que votre fournisseur l'affiche.")})
    mot_de_passe_destination = forms.CharField(
        label=gettext_lazy("Clé secrète S3 (« secret key », donnée avec la clé d'accès)"), widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    field_order = ["service", "region", "espace", "dossier", "identifiant", "mot_de_passe_destination", "conservation_jours", "partager", "mot_de_passe"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["dossier"] = DOSSIER
        if self.actuel.url:
            parties = urlsplit(self.actuel.url)
            espace, _barre, dossier = unquote(parties.path.strip("/")).partition("/")
            self.initial |= {"service": f"https://{parties.netloc}", "region": self.actuel.region, "espace": espace, "dossier": dossier}

    def clean_service(self):
        parties = urlsplit(self.cleaned_data["service"])
        if parties.scheme != "https" or "@" in parties.netloc or parties.path.strip("/") or parties.query or parties.fragment:
            raise forms.ValidationError(_("Saisissez seulement https:// et le nom du serveur, sans rien après. L'espace et le dossier ont leurs propres champs."))
        return f"https://{parties.netloc.lower()}"

    def clean_region(self):
        return self.cleaned_data["region"].lower()

    def connexion(self, donnees):
        return super().connexion(donnees | {"url": f"{donnees['service']}/{donnees['espace']}/{quote(donnees['dossier'])}"})


class AutorisationForm(DistantForm):
    """L'accès s'obtient sur la page du service (`attente`). Déjà raccordé, seuls le dossier et la conservation changent ici."""

    dossier = DossierField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.service = SERVICES[self.actuel.mode]
        if self.actuel.url:
            self.initial["dossier"] = self.service.separer(self.actuel.url)[1]
        else:
            self.initial["dossier"] = DOSSIER
            del self.fields["reconnecter"]

    def connexion(self, donnees):
        valeurs = {"url": self.actuel.url, "identifiant": self.actuel.identifiant}
        if donnees["dossier"] != self.initial["dossier"]:
            valeurs |= {"url": f"{self.service.separer(self.actuel.url)[0]}/{quote(donnees['dossier'])}"} | ETAT_NEUF
        return valeurs

    def clean(self):
        donnees = self.cleaned_data
        if self.errors:
            return donnees
        try:
            if self.actuel.url and not donnees["reconnecter"] and self.inchange(donnees):
                return super().clean()
            self.attente = self.service.demander(donnees[self.cle]) | {"mode": self.actuel.mode} | {n: donnees[n] for n in ("conservation_jours", "dossier", "partager")}
        except sauvegarde.ErreurSauvegarde as e:
            raise forms.ValidationError(_("La connexion n'a pas pu commencer, rien n'a été enregistré : %s") % e)
        return donnees


class NextcloudForm(AutorisationForm):
    cle = "url"
    url = forms.URLField(label=gettext_lazy("Adresse de votre Nextcloud (https)"), max_length=300, assume_scheme="https",
                         help_text=gettext_lazy("Par exemple https://nuage.exemple.org ou https://exemple.org/nextcloud."))
    reconnecter = forms.BooleanField(label=gettext_lazy("Me connecter de nouveau à Nextcloud (accès refusé, ou autre compte)"), required=False)
    field_order = ["url", "dossier", "conservation_jours", "reconnecter", "partager", "mot_de_passe"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.actuel.url:
            self.initial["url"] = nextcloud.racine(self.actuel.url)

    def inchange(self, donnees):
        return nextcloud.racine(donnees["url"]) == self.initial["url"]


class DropboxForm(AutorisationForm):
    cle = "identifiant"
    identifiant = forms.RegexField(
        r"^[A-Za-z0-9]{5,50}\Z", label=gettext_lazy("Clé de votre application Dropbox (« App key »)"),
        help_text=gettext_lazy("Sur dropbox.com/developers/apps, ouvrez votre application : la clé est dans l'onglet « Settings ». Ne saisissez pas « App secret », il ne sert pas."),
        error_messages={"invalid": gettext_lazy("Clé refusée : recopiez « App key » telle que Dropbox l'affiche, en lettres et chiffres.")},
    )
    dossier = DossierField(help_text=gettext_lazy("Créé s'il n'existe pas, dans le dossier que Dropbox réserve à votre application. Pour un sous-dossier, séparez par « / » : musique/sauvegardes. Un dossier par installation."))
    reconnecter = forms.BooleanField(label=gettext_lazy("Me connecter de nouveau à Dropbox (accès refusé, ou autre compte)"), required=False)
    field_order = ["identifiant", "dossier", "conservation_jours", "reconnecter", "partager", "mot_de_passe"]

    def inchange(self, donnees):
        return donnees["identifiant"] == self.actuel.identifiant


class GoogleForm(AutorisationForm):
    cle = "client"  # l'ID client et son code secret, réunis par clean()
    identifiant = forms.RegexField(
        r"^[0-9]+(-[a-z0-9]+)?\.apps\.googleusercontent\.com\Z", max_length=200, label=gettext_lazy("ID client de votre application Google (« Client ID »)"),
        error_messages={"invalid": gettext_lazy("ID client refusé : recopiez-le en entier depuis la console Google. Il finit par .apps.googleusercontent.com.")},
    )
    secret = forms.CharField(label=gettext_lazy("Code secret de votre application Google (« Client secret »)"), max_length=200,
                             widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))
    dossier = DossierField(help_text=gettext_lazy("Créé dans Google Drive par l'application, qui ne voit pas vos autres fichiers. Pour un sous-dossier, séparez par « / » : musique/sauvegardes. Un dossier par installation."))
    reconnecter = forms.BooleanField(label=gettext_lazy("Me connecter de nouveau à Google (accès refusé, ou autre compte)"), required=False)
    field_order = ["identifiant", "secret", "dossier", "conservation_jours", "reconnecter", "partager", "mot_de_passe"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["identifiant"].help_text = format_html(
            _("Dans la console Google, créez un client de type « Web application » et copiez cette adresse dans « Authorized redirect URIs » : {}"), format_html("<code>{}</code>", google.adresse_retour()),
        )
        if self.actuel.mot_de_passe:
            self.fields["secret"].required = False
            self.fields["secret"].help_text = _("Laissez vide pour garder celui enregistré, si l'ID client ne change pas.")

    def clean(self):
        donnees = self.cleaned_data
        if not self.errors:
            secret = donnees["secret"] or (google.code_secret(self.actuel) if self.meme_client(donnees) else "")
            if secret:
                donnees["client"] = (donnees["identifiant"], secret)
            else:
                self.add_error("secret", _("Saisissez le code secret affiché par la console Google avec cet ID client."))
        return super().clean()

    def meme_client(self, donnees):
        return donnees["identifiant"] == self.actuel.identifiant

    def inchange(self, donnees):
        return self.meme_client(donnees) and not donnees["secret"]


# Modes proposés, dans l'ordre d'affichage : formulaire et présentation. Un mode absent d'ici ne peut pas être ajouté.
MODES = {
    "local": (EmplacementForm, gettext_lazy("Un dossier du serveur, choisi à l'installation : rien d'autre à préparer. Attention : une panne du serveur emporterait aussi ces sauvegardes. Ajoutez si possible un second emplacement ailleurs.")),
    "nextcloud": (NextcloudForm, gettext_lazy("Votre espace Nextcloud, sur un autre serveur. Vous donnez son adresse, puis vous vous connectez sur sa page : aucun mot de passe Nextcloud à saisir ici. Un dossier réservé aux sauvegardes y est créé.")),
    "webdav": (WebDAVForm, gettext_lazy("Un espace de stockage en ligne, sur un autre serveur, joint par son adresse WebDAV. Pour Nextcloud, choisissez plutôt « Nextcloud » : c'est plus simple.")),
    "kdrive": (KDriveForm, gettext_lazy("Le stockage en ligne d'Infomaniak. Créez d'abord un mot de passe d'application dans votre compte Infomaniak. Une offre payante peut être nécessaire.")),
    "pcloud": (PCloudForm, gettext_lazy("Le stockage en ligne pCloud. Une offre payante peut être nécessaire.")),
    "s3": (S3Form, gettext_lazy("Un espace de stockage loué chez OVHcloud, Scaleway ou un autre fournisseur compatible S3. Créez d'abord l'espace (« bucket ») et une paire de clés chez lui.")),
    "dropbox": (DropboxForm, gettext_lazy("Votre espace Dropbox. Créez d'abord votre propre application Dropbox, gratuitement : la documentation (« Sauvegardes et restauration ») donne les étapes. Aucun mot de passe Dropbox à saisir ici.")),
    "google": (GoogleForm, gettext_lazy("Votre espace Google Drive. Créez d'abord votre propre application Google, gratuitement : la documentation (« Sauvegardes et restauration ») donne les étapes. Aucun mot de passe Google à saisir ici.")),
}


class FrequenceForm(MotDePasseForm):
    frequence_jours = forms.IntegerField(
        label=gettext_lazy("Une sauvegarde tous les (jours)"), min_value=1, max_value=365, help_text=gettext_lazy("1 : chaque jour. Vaut pour tous les emplacements."),
    )
    field_order = ["frequence_jours", "mot_de_passe"]


class PhraseForm(MotDePasseForm):
    phrase = forms.CharField(label=gettext_lazy("Phrase secrète (12 caractères au moins)"), min_length=sauvegarde.PHRASE_MIN, max_length=500)
    confirmation = forms.CharField(label=gettext_lazy("La même phrase, une seconde fois"), max_length=500)
    notee = forms.BooleanField(label=gettext_lazy("J'ai noté la phrase secrète hors du serveur"))
    effacer = forms.BooleanField(label=gettext_lazy("J'accepte que toutes les sauvegardes existantes soient effacées et inutilisables"))
    field_order = ["phrase", "confirmation", "notee", "effacer", "mot_de_passe"]

    def __init__(self, *args, generee, effacement, **kwargs):
        super().__init__(*args, **kwargs)
        # Générée, la phrase doit se lire ; tapée, elle n'est jamais renvoyée au navigateur.
        widget = forms.TextInput if generee else forms.PasswordInput
        for nom in ("phrase", "confirmation"):
            self.fields[nom].widget = widget(attrs={"autocomplete": "off" if generee else "new-password", "spellcheck": "false"})
            self.fields[nom].widget.attrs.update(self.fields[nom].widget_attrs(self.fields[nom].widget))
        if not effacement:
            del self.fields["effacer"]

    def clean(self):
        donnees = super().clean()
        if "phrase" in donnees and donnees["phrase"] != donnees.get("confirmation"):
            self.add_error("confirmation", _("Les deux phrases diffèrent."))
        return donnees


def administrateur(vue):
    @wraps(vue)
    def enveloppe(request, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied
        return vue(request, ReglageSauvegarde.charger(), **kwargs)

    return enveloppe


def page(request, gabarit, **contexte):
    contexte["onglets"] = onglets_reglages(request.user, "sauvegardes")
    return render(request, f"socle/{gabarit}.html", contexte)


@never_cache
@administrateur
def etat(request, reglage):
    emplacements = EmplacementSauvegarde.objects.all()
    for e in emplacements:
        e.alerte = sauvegarde.alerte_emplacement(reglage, e)
        e.dossier = dropbox.separer(e.url)[1] if e.mode in ("dropbox", "google") else ""
        try:
            e.liste = [(nom, sauvegarde.commande_restauration(nom, e.mode)) for nom in sauvegarde.lister(e)]
        except sauvegarde.ErreurSauvegarde as erreur:
            e.erreur = str(erreur)
    return page(
        request, "sauvegardes", reglage=reglage, emplacements=emplacements,
        en_cours=sauvegarde.en_cours(reglage), suspension=sauvegarde.suspension(), reste_a_ajouter=len(emplacements) < len(MODES),
    )


@require_POST
@administrateur
def maintenant(request, reglage):
    if not (reglage.cle and EmplacementSauvegarde.objects.exists()):
        messages.error(request, _("Terminez d'abord la configuration."))
    elif texte := sauvegarde.restauration_inachevee() or sauvegarde.suspension():
        messages.error(request, texte)
    elif sauvegarde.en_cours(reglage):
        messages.error(request, _("Une sauvegarde est déjà en cours."))
    else:
        sauvegarde.lancer()
        journaliser(request.user, _("Sauvegarde demandée"), reglage)
        messages.success(request, _("Sauvegarde lancée : actualisez la page dans un instant."))
    return redirect("reglages_sauvegardes")


@sensitive_post_parameters()
@never_cache
@administrateur
def reprendre(request, reglage):
    form = MotDePasseForm(request.POST or None, compte=request.user)
    if form.is_valid():
        try:
            sauvegarde.reprendre_envois()
        except sauvegarde.ErreurSauvegarde as e:
            form.add_error(None, str(e))
        else:
            journaliser(request.user, _("Envois de sauvegardes repris après une restauration"), reglage, niveau=Journal.Niveau.WARNING)
            messages.success(request, _("Envois repris : la prochaine sauvegarde partira selon la fréquence réglée."))
            return redirect("reglages_sauvegardes")
    return render(request, "socle/supprimer.html", {
        "titre": _("Reprendre les envois ?"), "form": form, "bouton": _("Reprendre les envois"), "retour": reverse("reglages_sauvegardes"),
        "detail": _("Seulement sur la vraie instance. Une copie d'essai écrirait dans les sauvegardes de la vraie instance et en effacerait : retirez plutôt ses emplacements."),
    })


def etape(request, form, numero, titre, reglage, **contexte):
    # Première configuration : on montre le numéro de l'étape.
    return page(request, "sauvegardes_etape", form=form, numero=None if reglage.cle else numero, titre_etape=titre, **contexte)


@administrateur
def ajouter(request, reglage):
    pris = set(EmplacementSauvegarde.objects.values_list("mode", flat=True))
    modes = [(mode, EmplacementSauvegarde.Mode(mode).label, texte) for mode, (_form, texte) in MODES.items() if mode not in pris]
    if not modes:
        return redirect("reglages_sauvegardes")
    return page(request, "sauvegardes_ajouter", modes=modes, numero=None if reglage.cle else 1)


@sensitive_post_parameters()
@never_cache
@administrateur
def destination(request, reglage, mode):
    if mode not in MODES:
        raise Http404
    formulaire, texte = MODES[mode]
    emplacement = EmplacementSauvegarde.objects.filter(mode=mode).first() or EmplacementSauvegarde(mode=mode)
    form = formulaire(request.POST or None, compte=request.user, emplacement=emplacement)
    if form.is_valid() and (texte := refus_en_cours(mode)):
        form.add_error(None, texte)
    elif form.is_valid():
        if form.attente:
            _abandonner(request)
            request.session[ATTENTE] = form.attente
            return redirect("reglages_sauvegardes_connexion", mode=mode)
        form.enregistrer()
        messages.success(request, _("%s : essai réussi, emplacement enregistré.") % emplacement)
        return redirect("reglages_sauvegardes" if reglage.cle else "reglages_sauvegardes_phrase")
    return etape(request, form, 2, str(emplacement), reglage, texte=texte, bouton=_("Continuer") if mode in SERVICES else _("Tester et enregistrer"))


def refus_en_cours(mode):
    """Pourquoi l'emplacement réglé ne peut pas changer pour l'instant, ou None."""
    if EmplacementSauvegarde.objects.filter(mode=mode).exists() and sauvegarde.en_cours(ReglageSauvegarde.charger()):
        return _("Une sauvegarde est en cours, cet emplacement n'a pas été changé : attendez qu'elle se termine, puis recommencez.")
    return None


def acces_garde(emplacement):
    """Une copie d'essai partage l'accès de la vraie instance, le révoquer la couperait."""
    return _("L'accès à %(service)s n'a pas été révoqué, car une autre instance s'en sert peut-être. Si ce n'est pas le cas, %(retrait)s.") % {
        "service": emplacement, "retrait": SERVICES[emplacement.mode].retrait(),
    }


def _revoquer(emplacement):
    """Révoque l'accès chez le service. Sinon, ce qu'il faut en dire à l'administrateur."""
    service = SERVICES[emplacement.mode]
    if emplacement.acces_partage or sauvegarde.suspension():
        return acces_garde(emplacement)
    return None if service.revoquer(emplacement) else service.avis_revocation()


def _abandonner(request):
    """Oublie la demande de connexion en cours, et révoque l'accès si elle l'avait déjà obtenu."""
    demande = request.session.pop(ATTENTE, None)
    if demande and "recu" in demande and (avis := _revoquer(EmplacementSauvegarde(mode=demande["mode"], **demande["recu"]))):
        messages.warning(request, avis)


@sensitive_post_parameters("code")
@never_cache
@administrateur
def connexion(request, reglage, mode):
    """Seconde moitié de l'ajout d'un des `SERVICES` : le mot de passe du compte a été vérifié pour ouvrir la demande."""
    demande = request.session.get(ATTENTE)
    recommencer = redirect("reglages_sauvegardes_destination", mode=mode)
    service = SERVICES.get(mode)
    if not service or not demande or demande.get("mode") != mode or time.time() - demande["heure"] > service.DUREE:
        _abandonner(request)
        messages.error(request, _("Aucune demande de connexion en cours, ou elle a expiré : recommencez."))
        return recommencer
    if "recu" in demande and "annuler" in request.POST:
        _abandonner(request)
        return recommencer
    if request.method == "POST" and (texte := refus_en_cours(mode)):  # la demande reste valable
        messages.error(request, texte)
        return redirect("reglages_sauvegardes_connexion", mode=mode)
    if "recu" in demande:  # accès obtenu : le dossier est déjà utilisé, à confirmer
        if request.POST.get("partager"):
            del request.session[ATTENTE]
            return _garder(request, reglage, EmplacementSauvegarde(mode=mode, **demande["recu"]), demande)
        return etape(request, None, 2, _("Ce dossier est déjà utilisé"), reglage, partage=partage(), bouton=_("Enregistrer"))
    if mode == "google":  # l'accord revient par `retour_google`
        return etape(request, None, 2, _("Autoriser l'application dans Google Drive"), reglage, connexion=demande["connexion"], retour=google.adresse_retour())
    if request.method == "POST":
        return _recevoir(request, reglage, demande, request.POST.get("code", "").strip())
    return etape(request, None, 2, _("Autoriser l'application dans %s") % EmplacementSauvegarde.Mode(mode).label, reglage, connexion=demande["connexion"], code=mode == "dropbox",
                 bouton=_("Valider le code") if mode == "dropbox" else _("J'ai autorisé, vérifier"))


@never_cache
@administrateur
def retour_google(request, reglage):
    """Google y renvoie l'administrateur. Le `state`, gardé dans sa session et valable une fois, prouve que la demande vient de lui."""
    page_connexion = redirect("reglages_sauvegardes_connexion", mode="google")
    demande = request.session.get(ATTENTE)
    if not demande or demande.get("mode") != "google" or "recu" in demande or time.time() - demande["heure"] > google.DUREE:
        return page_connexion  # elle explique et fait le ménage
    if not google.etat_valide(demande, request.GET.get("state", "")):
        messages.error(request, _("Cette réponse de Google ne correspond pas à la demande en cours : cliquez de nouveau sur « Se connecter avec Google »."))
        return page_connexion
    if texte := refus_en_cours("google"):
        messages.error(request, texte)
        return page_connexion
    request.session[ATTENTE] = google.renouveler(demande)  # pour un nouvel essai, sans tout ressaisir
    if request.GET.get("error"):
        messages.error(request, _("Google n'a pas donné l'accès, rien n'a été enregistré. Pour réessayer, cliquez sur « Se connecter avec Google » et acceptez. Si Google bloque l'accès, vérifiez votre application dans la console Google (voir la documentation)."))
        return page_connexion
    return _recevoir(request, reglage, demande, request.GET.get("code", ""))


def _recevoir(request, reglage, demande, code):
    mode, service = demande["mode"], SERVICES[demande["mode"]]
    try:
        nouveau = service.recevoir(demande | {"code": code})
    except sauvegarde.ErreurSauvegarde as e:  # la demande reste valable
        messages.error(request, _("Vérification impossible : %s") % e)
        return redirect("reglages_sauvegardes_connexion", mode=mode)
    if nouveau is None:
        messages.warning(request, _("%s n'a pas encore reçu votre autorisation. Terminez sur sa page, puis vérifiez de nouveau.") % EmplacementSauvegarde.Mode(mode).label)
        return redirect("reglages_sauvegardes_connexion", mode=mode)
    del request.session[ATTENTE]  # le service ne donne l'accès qu'une fois
    try:
        occupe = service.raccorder(nouveau, demande["dossier"])
    except sauvegarde.ErreurSauvegarde as e:
        messages.error(request, _("L'essai a échoué, rien n'a été enregistré : %s") % e)
        return redirect("reglages_sauvegardes_destination", mode=mode)
    ancien = EmplacementSauvegarde.objects.filter(mode=mode).first()
    if occupe and not demande["partager"] and not (ancien and ancien.url == nouveau.url):
        request.session[ATTENTE] = demande | {"recu": {n: getattr(nouveau, n) for n in ("url", "identifiant", "mot_de_passe")}}
        return redirect("reglages_sauvegardes_connexion", mode=mode)
    return _garder(request, reglage, nouveau, demande)


def _garder(request, reglage, nouveau, demande):
    ancien = EmplacementSauvegarde.objects.filter(mode=nouveau.mode).first()
    valeurs = {n: getattr(nouveau, n) for n in ("url", "identifiant", "mot_de_passe")} | {"conservation_jours": demande["conservation_jours"]}
    # Google révoque par projet et par compte : pour les mêmes, le nouvel accès reste lié à celui de l'autre instance.
    valeurs["acces_partage"] = bool(ancien and ancien.acces_partage and nouveau.mode == "google" and google.separer(ancien.url)[0] == google.separer(nouveau.url)[0])
    if not ancien or ancien.url != nouveau.url:
        valeurs |= ETAT_NEUF
    EmplacementSauvegarde.objects.update_or_create(mode=nouveau.mode, defaults=valeurs)
    sauvegarde.marquer(nouveau)
    messages.success(request, _("%s : essai réussi, emplacement enregistré.") % nouveau)
    if ancien and (avis := _revoquer(ancien)):
        messages.warning(request, _("Ancien accès : %s") % avis)
    return redirect("reglages_sauvegardes" if reglage.cle else "reglages_sauvegardes_phrase")


@sensitive_post_parameters()
@never_cache
@administrateur
def retirer(request, reglage, mode):
    emplacement = get_object_or_404(EmplacementSauvegarde, mode=mode)
    form = MotDePasseForm(request.POST or None, compte=request.user)
    if form.is_valid() and (texte := refus_en_cours(mode)):
        form.add_error(None, texte)
    elif form.is_valid():
        emplacement.delete()
        messages.success(request, _("%s : emplacement retiré. Ses sauvegardes n'ont pas été effacées.") % emplacement)
        if mode in SERVICES and (avis := _revoquer(emplacement)):
            messages.warning(request, avis)
        return redirect("reglages_sauvegardes")
    detail = _("Plus aucune sauvegarde n'y sera envoyée. Celles qui s'y trouvent ne sont pas effacées.")
    if not EmplacementSauvegarde.objects.exclude(mode=mode).exists():
        detail += " " + _("C'est le seul emplacement : il n'y aura plus de sauvegarde automatique.")
    return render(request, "socle/supprimer.html", {
        "titre": _("Retirer l'emplacement « %s » ?") % emplacement, "detail": detail, "form": form,
        "bouton": _("Retirer"), "retour": reverse("reglages_sauvegardes"),
    })


@sensitive_post_parameters()
@never_cache
@administrateur
def frequence(request, reglage):
    form = FrequenceForm(request.POST or None, compte=request.user, initial={"frequence_jours": reglage.frequence_jours})
    if form.is_valid():
        reglage.frequence_jours = form.cleaned_data["frequence_jours"]
        reglage.save(update_fields=["frequence_jours"])  # le reste appartient à la sauvegarde en cours
        messages.success(request, _("Fréquence enregistrée."))
        return redirect("reglages_sauvegardes")
    return etape(request, form, None, _("Fréquence"), reglage, bouton=_("Enregistrer"))


@sensitive_post_parameters()
@never_cache
@administrateur
def phrase(request, reglage):
    emplacements = EmplacementSauvegarde.objects.all()
    if not emplacements:
        return redirect("reglages_sauvegardes_ajouter")
    if texte := sauvegarde.suspension():
        messages.error(request, texte)
        return redirect("reglages_sauvegardes")
    existantes, injoignables = 0, []
    for e in emplacements:
        try:
            existantes += len(sauvegarde.lister(e))
        except sauvegarde.ErreurSauvegarde as erreur:
            injoignables.append(_("%(emplacement)s est inaccessible : %(erreur)s") % {"emplacement": e, "erreur": erreur})
    for texte in injoignables:
        messages.warning(request, texte)
    if len(injoignables) == len(emplacements):
        return redirect("reglages_sauvegardes")
    if injoignables:
        messages.warning(request, _("Vous pouvez continuer : les autres emplacements recevront la sauvegarde. Celui qui ne répond pas la recevra quand il répondra, et ses anciennes sauvegardes seront alors effacées."))
    generee = "generate" in request.GET or "generee" in request.POST
    initial = {}
    if generee and request.method == "GET":
        initial["phrase"] = initial["confirmation"] = "-".join("".join(secrets.choice(ALPHABET) for _i in range(5)) for _j in range(5))
    form = PhraseForm(request.POST or None, compte=request.user, initial=initial, generee=generee, effacement=bool(reglage.cle or existantes or injoignables))
    if form.is_valid():
        if texte := sauvegarde.restauration_inachevee():
            form.add_error(None, texte)
        elif sauvegarde.en_cours(reglage):
            form.add_error(None, _("Une sauvegarde est déjà en cours : réessayez quand elle sera finie."))
        else:
            sauvegarde.lancer("--new-passphrase", phrase=form.cleaned_data["phrase"])
            journaliser(request.user, _("Phrase secrète des sauvegardes changée") if reglage.cle else _("Phrase secrète des sauvegardes définie"), reglage, niveau=Journal.Niveau.WARNING)
            messages.success(request, _("Sauvegarde lancée avec cette phrase : elle sera en service dès que la sauvegarde aura réussi. Actualisez la page dans un instant."))
            return redirect("reglages_sauvegardes")
    titre = _("Régénérer la phrase secrète") if reglage.cle else _("Phrase secrète et première sauvegarde")
    return etape(
        request, form, 3, titre, reglage, phrase=True, generee=generee, existantes=existantes, changement=bool(reglage.cle),
        bouton=_("Sauvegarder avec cette phrase"),
    )
