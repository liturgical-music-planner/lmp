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
from .droits import journaliser
from .models import Journal, ReglageSauvegarde
from .views import onglets_reglages
from .vues_double_auth import MotDePasseForm

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # sans i, l, o, 0, 1 : la phrase se recopie à la main


class DestinationForm(MotDePasseForm):
    destination = forms.ChoiceField(label=gettext_lazy("Destination"), choices=ReglageSauvegarde.Destination.choices, required=False)
    url = forms.URLField(label=gettext_lazy("Adresse du dossier (https)"), max_length=500, required=False, assume_scheme="https")
    identifiant = forms.CharField(label=gettext_lazy("Identifiant"), max_length=200, required=False)
    mot_de_passe_destination = forms.CharField(
        label=gettext_lazy("Mot de passe de la destination"), required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=gettext_lazy("Nextcloud : de préférence un mot de passe d'application. Vide : garder celui enregistré, si l'adresse et l'identifiant ne changent pas."),
    )
    field_order = ["destination", "url", "identifiant", "mot_de_passe_destination", "mot_de_passe"]

    def __init__(self, *args, reglage, **kwargs):
        initial = {c: getattr(reglage, c) for c in ("destination", "url", "identifiant")}
        super().__init__(*args, initial=initial, **kwargs)
        self.reglage = reglage

    def clean(self):
        donnees, reglage = super().clean(), self.reglage
        if self.errors:  # aucun essai réseau tant que la saisie ou le mot de passe du compte est refusé
            return donnees
        secret = donnees["mot_de_passe_destination"]
        # Un mot de passe enregistré ne part jamais vers une autre adresse.
        meme = reglage.mot_de_passe and (donnees["url"], donnees["identifiant"]) == (reglage.url, reglage.identifiant)
        reglage.destination = donnees["destination"]
        if reglage.destination == "webdav":
            if not (donnees["url"] and donnees["identifiant"] and (secret or meme)):
                raise forms.ValidationError(_("Indiquez l'adresse, l'identifiant et le mot de passe de la destination."))
            reglage.url, reglage.identifiant = donnees["url"], donnees["identifiant"]
            if secret:
                reglage.definir_mot_de_passe(secret)
        if reglage.destination:
            try:
                sauvegarde.verifier_destination(reglage)
            except sauvegarde.ErreurSauvegarde as e:
                raise forms.ValidationError(_("Destination inaccessible : %s") % e)
        return donnees


class FrequenceForm(MotDePasseForm):
    frequence_jours = forms.IntegerField(label=gettext_lazy("Une sauvegarde tous les (jours)"), min_value=1, max_value=365)
    conservation_jours = forms.IntegerField(
        label=gettext_lazy("Conservation (jours)"), min_value=0, max_value=3650,
        help_text=gettext_lazy("Les sauvegardes plus anciennes sont effacées. 0 : tout garder."),
    )
    field_order = ["frequence_jours", "conservation_jours", "mot_de_passe"]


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
    liste, erreur = [], ""
    if reglage.destination:
        try:
            liste = sauvegarde.lister(reglage)
        except sauvegarde.ErreurSauvegarde as e:
            erreur = str(e)
    return page(
        request, "sauvegardes", reglage=reglage, liste=liste, erreur=erreur,
        en_cours=sauvegarde.en_cours(reglage), alerte=sauvegarde.alerte(reglage),
    )


@require_POST
@administrateur
def maintenant(request, reglage):
    if not (reglage.destination and reglage.cle):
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
    form = DestinationForm(request.POST or None, compte=request.user, reglage=reglage)
    if form.is_valid():
        reglage.save(update_fields=["destination", "url", "identifiant", "mot_de_passe"])  # le reste appartient à la sauvegarde en cours
        messages.success(request, _("Destination vérifiée et enregistrée.") if reglage.destination else _("Sauvegardes automatiques arrêtées."))
        return redirect("reglages_sauvegardes_frequence" if reglage.destination and not reglage.cle else "reglages_sauvegardes")
    return etape(request, form, 1, _("Destination"), reglage, bouton=_("Tester et enregistrer"))


@sensitive_post_parameters()
@never_cache
@administrateur
def frequence(request, reglage):
    initial = {"frequence_jours": reglage.frequence_jours, "conservation_jours": reglage.conservation_jours}
    form = FrequenceForm(request.POST or None, compte=request.user, initial=initial)
    if form.is_valid():
        reglage.frequence_jours, reglage.conservation_jours = form.cleaned_data["frequence_jours"], form.cleaned_data["conservation_jours"]
        reglage.save(update_fields=["frequence_jours", "conservation_jours"])
        messages.success(request, _("Réglages enregistrés."))
        return redirect("reglages_sauvegardes" if reglage.cle else "reglages_sauvegardes_phrase")
    return etape(request, form, 2, _("Fréquence et conservation"), reglage, bouton=_("Enregistrer"))


@sensitive_post_parameters()
@never_cache
@administrateur
def phrase(request, reglage):
    if not reglage.destination:
        return redirect("reglages_sauvegardes_destination")
    try:
        existantes = len(sauvegarde.lister(reglage))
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
