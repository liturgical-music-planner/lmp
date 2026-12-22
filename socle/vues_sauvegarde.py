"""Réglages › Sauvegardes, réservés aux administrateurs : parcours de configuration, état, phrase secrète."""

import secrets
from functools import wraps

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from . import sauvegarde
from .chiffrement import chiffrer
from .droits import journaliser
from .models import EmplacementSauvegarde, Journal, ReglageSauvegarde
from .views import onglets_reglages
from .vues_double_auth import MotDePasseForm

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # sans i, l, o, 0, 1 : la phrase se recopie à la main


class DestinationForm(MotDePasseForm):
    destination = forms.ChoiceField(label=gettext_lazy("Destination"), required=False, choices=[
        ("", gettext_lazy("Pas de sauvegarde automatique")), ("local", gettext_lazy("Dossier du serveur")), ("webdav", gettext_lazy("Nextcloud ou WebDAV")),
    ])
    url = forms.URLField(label=gettext_lazy("Adresse du dossier (https)"), max_length=500, required=False, assume_scheme="https")
    identifiant = forms.CharField(label=gettext_lazy("Identifiant"), max_length=200, required=False)
    mot_de_passe_destination = forms.CharField(
        label=gettext_lazy("Mot de passe de la destination"), required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=gettext_lazy("Nextcloud : de préférence un mot de passe d'application. Vide : garder celui enregistré, si l'adresse et l'identifiant ne changent pas."),
    )
    field_order = ["destination", "url", "identifiant", "mot_de_passe_destination", "mot_de_passe"]

    def __init__(self, *args, **kwargs):
        self.actuel = EmplacementSauvegarde.objects.filter(mode="webdav").first() or EmplacementSauvegarde(mode="webdav")
        premier = EmplacementSauvegarde.objects.first()
        initial = {"destination": premier.mode if premier else "", "url": self.actuel.url, "identifiant": self.actuel.identifiant}
        super().__init__(*args, initial=initial, **kwargs)

    def clean(self):
        donnees = super().clean()
        if self.errors:  # aucun essai réseau tant que la saisie ou le mot de passe du compte est refusé
            return donnees
        self.valeurs, secret = {}, donnees["mot_de_passe_destination"]
        if donnees["destination"] == "webdav":
            # Un mot de passe enregistré ne part jamais vers une autre adresse.
            meme = (donnees["url"], donnees["identifiant"]) == (self.actuel.url, self.actuel.identifiant)
            if not (donnees["url"] and donnees["identifiant"] and (secret or meme and self.actuel.mot_de_passe)):
                raise forms.ValidationError(_("Indiquez l'adresse, l'identifiant et le mot de passe de la destination."))
            self.valeurs = {"url": donnees["url"], "identifiant": donnees["identifiant"]}
            if secret:
                self.valeurs["mot_de_passe"] = chiffrer(secret)
            if not meme:  # autre dossier : l'état de l'ancien n'y vaut rien
                self.valeurs |= {"reussie_le": None, "echec_le": None, "echec": "", "a_vider": False}
        if donnees["destination"]:
            essai = EmplacementSauvegarde(mode=donnees["destination"], **{"mot_de_passe": self.actuel.mot_de_passe} | self.valeurs)
            try:
                sauvegarde.verifier_destination(essai)
            except sauvegarde.ErreurSauvegarde as e:
                raise forms.ValidationError(_("Destination inaccessible : %s") % e)
        return donnees

    def enregistrer(self):
        """Ajoute ou modifie l'emplacement choisi, sans toucher aux autres ; aucun choisi : les retire tous, sans effacer leurs sauvegardes."""
        if mode := self.cleaned_data["destination"]:
            EmplacementSauvegarde.objects.update_or_create(mode=mode, defaults=self.valeurs)
        else:
            EmplacementSauvegarde.objects.all().delete()


class FrequenceForm(MotDePasseForm):
    """La fréquence commune, et un champ `conservation_<mode>` par emplacement."""

    frequence_jours = forms.IntegerField(label=gettext_lazy("Une sauvegarde tous les (jours)"), min_value=1, max_value=365)

    def __init__(self, *args, emplacements, **kwargs):
        super().__init__(*args, **kwargs)
        for e in emplacements:
            self.fields[f"conservation_{e.mode}"] = forms.IntegerField(
                label=_("Conservation (jours) : %s") % e, min_value=0, max_value=3650, initial=e.conservation_jours,
                help_text=_("Les sauvegardes plus anciennes sont effacées. 0 : tout garder."),
            )
        self.order_fields(["frequence_jours", *(n for n in self.fields if n.startswith("conservation_")), "mot_de_passe"])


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
    def enveloppe(request):
        if not request.user.is_superuser:
            raise PermissionDenied
        return vue(request, ReglageSauvegarde.charger())

    return enveloppe


def page(request, gabarit, **contexte):
    contexte["onglets"] = onglets_reglages(request.user, "sauvegardes")
    return render(request, f"socle/{gabarit}.html", contexte)


@never_cache
@administrateur
def etat(request, reglage):
    emplacements = EmplacementSauvegarde.objects.all()
    for e in emplacements:
        try:
            e.liste = sauvegarde.lister(e)
        except sauvegarde.ErreurSauvegarde as erreur:
            e.erreur = str(erreur)
    return page(
        request, "sauvegardes", reglage=reglage, emplacements=emplacements,
        en_cours=sauvegarde.en_cours(reglage), alerte=sauvegarde.alerte(reglage),
    )


@require_POST
@administrateur
def maintenant(request, reglage):
    if not (reglage.cle and EmplacementSauvegarde.objects.exists()):
        messages.error(request, _("Terminez d'abord la configuration."))
    elif sauvegarde.en_cours(reglage):
        messages.error(request, _("Une sauvegarde est déjà en cours."))
    else:
        sauvegarde.lancer()
        journaliser(request.user, _("Sauvegarde demandée"), reglage)
        messages.success(request, _("Sauvegarde lancée : actualisez la page dans un instant."))
    return redirect("reglages_sauvegardes")


def etape(request, form, numero, titre, reglage, **contexte):
    # Première configuration : on montre le numéro de l'étape.
    return page(request, "sauvegardes_etape", form=form, numero=None if reglage.cle else numero, titre_etape=titre, **contexte)


@sensitive_post_parameters()
@never_cache
@administrateur
def destination(request, reglage):
    form = DestinationForm(request.POST or None, compte=request.user)
    if form.is_valid():
        form.enregistrer()
        choisie = form.cleaned_data["destination"]
        messages.success(request, _("Destination vérifiée et enregistrée.") if choisie else _("Sauvegardes automatiques arrêtées."))
        return redirect("reglages_sauvegardes_frequence" if choisie and not reglage.cle else "reglages_sauvegardes")
    return etape(request, form, 1, _("Destination"), reglage, bouton=_("Tester et enregistrer"))


@sensitive_post_parameters()
@never_cache
@administrateur
def frequence(request, reglage):
    emplacements = EmplacementSauvegarde.objects.all()
    form = FrequenceForm(request.POST or None, compte=request.user, initial={"frequence_jours": reglage.frequence_jours}, emplacements=emplacements)
    if form.is_valid():
        reglage.frequence_jours = form.cleaned_data["frequence_jours"]
        reglage.save(update_fields=["frequence_jours"])  # le reste appartient à la sauvegarde en cours
        for e in emplacements:
            e.conservation_jours = form.cleaned_data[f"conservation_{e.mode}"]
            e.save(update_fields=["conservation_jours"])
        messages.success(request, _("Réglages enregistrés."))
        return redirect("reglages_sauvegardes" if reglage.cle else "reglages_sauvegardes_phrase")
    return etape(request, form, 2, _("Fréquence et conservation"), reglage, bouton=_("Enregistrer"))


@sensitive_post_parameters()
@never_cache
@administrateur
def phrase(request, reglage):
    emplacements = EmplacementSauvegarde.objects.all()
    if not emplacements:
        return redirect("reglages_sauvegardes_destination")
    try:
        existantes = sum(len(sauvegarde.lister(e)) for e in emplacements)
    except sauvegarde.ErreurSauvegarde as e:
        messages.error(request, _("Destination inaccessible : %s") % e)
        return redirect("reglages_sauvegardes")
    generee = "generate" in request.GET or "generee" in request.POST
    initial = {}
    if generee and request.method == "GET":
        initial["phrase"] = initial["confirmation"] = "-".join("".join(secrets.choice(ALPHABET) for _i in range(5)) for _j in range(5))
    form = PhraseForm(request.POST or None, compte=request.user, initial=initial, generee=generee, effacement=bool(reglage.cle or existantes))
    if form.is_valid():
        if sauvegarde.en_cours(reglage):
            form.add_error(None, _("Une sauvegarde est déjà en cours : réessayez quand elle sera finie."))
        else:
            sauvegarde.lancer("--nouvelle-phrase", phrase=form.cleaned_data["phrase"])
            journaliser(request.user, _("Phrase secrète des sauvegardes changée") if reglage.cle else _("Phrase secrète des sauvegardes définie"), reglage, niveau=Journal.Niveau.WARNING)
            messages.success(request, _("Sauvegarde lancée avec cette phrase : elle sera en service dès que la sauvegarde aura réussi. Actualisez la page dans un instant."))
            return redirect("reglages_sauvegardes")
    titre = _("Régénérer la phrase secrète") if reglage.cle else _("Phrase secrète et première sauvegarde")
    return etape(
        request, form, 3, titre, reglage, phrase=True, generee=generee, existantes=existantes, changement=bool(reglage.cle),
        bouton=_("Sauvegarder avec cette phrase"),
    )
