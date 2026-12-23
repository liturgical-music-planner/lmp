"""Assistant de premier lancement : ouvert tant que l'instance n'a aucun compte, protégé par un jeton.

Fermé dès le premier compte, définitivement : un compte n'est jamais supprimé (un départ l'anonymise), et une
instance dont tous les administrateurs sont désactivés garde donc les siens. Ses étapes suivantes ne servent
qu'à l'administrateur qu'il vient de créer, dans la même session ; sinon, tout se termine dans Réglages.
"""

import sys
import time
from functools import wraps

from django import forms
from django.conf import settings
from django.contrib.auth import login, password_validation
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters

from . import debit
from .apps import MAITRE, TECHNIQUE
from .droits import journaliser
from .forms import ServeurEmailForm
from .fuseau import valides as fuseaux
from .langues import traduire_depart
from .models import Instance, Journal, ReglageEmail, Utilisateur
from .vues_email import essayer

ESSAIS = 10  # par heure et par adresse ; le jeton (96 bits) ne se devine pas, la limite freine seulement
SESSION = "installation"  # [pk de l'administrateur créé, heure] : lui seul voit les étapes suivantes
DUREE = 3600  # secondes : un navigateur laissé ouvert ne garde pas l'accès au serveur d'e-mails sans mot de passe


def ouvert():
    return not settings.DEMO and not Utilisateur.objects.exists()


def renvoi(get_response):
    """Tant que l'assistant est ouvert, toute page y mène (les fichiers statiques passent avant)."""

    def middleware(request):
        if request.path_info != reverse("installation") and ouvert():
            return redirect("installation")
        return get_response(request)

    return middleware


def annoncer():
    """Au démarrage du serveur, dans les journaux du conteneur : le jeton n'est affiché que s'il ne vient pas du .env."""
    try:
        if not ouvert():
            return
    except DatabaseError:
        return
    if settings.JETON_DU_ENV:
        texte = "Installation : ouvrez l'application et saisissez le jeton JETON_INSTALLATION du fichier .env."
    else:
        texte = f"Installation : ouvrez l'application et saisissez ce jeton : {settings.JETON_INSTALLATION}"
    print(texte, file=sys.stderr, flush=True)


class CompteForm(forms.Form):
    jeton = forms.CharField(
        label=gettext_lazy("Jeton d'installation"), widget=forms.PasswordInput(attrs={"autocomplete": "off"}),
        help_text=gettext_lazy("Affiché dans les journaux du serveur au démarrage (docker compose logs app), ou variable JETON_INSTALLATION du fichier .env."),
    )
    email = forms.EmailField(label=gettext_lazy("E-mail"), max_length=254, widget=forms.EmailInput(attrs={"autocomplete": "email"}))
    prenom = forms.CharField(label=gettext_lazy("Prénom"), max_length=100, widget=forms.TextInput(attrs={"autocomplete": "given-name"}))
    nom = forms.CharField(label=gettext_lazy("Nom"), max_length=100, widget=forms.TextInput(attrs={"autocomplete": "family-name"}))
    mot_de_passe1 = forms.CharField(
        label=gettext_lazy("Mot de passe"), strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=password_validation.password_validators_help_text_html(),
    )
    mot_de_passe2 = forms.CharField(
        label=gettext_lazy("Confirmation du mot de passe"), strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean_jeton(self):
        if not constant_time_compare(self.cleaned_data["jeton"].strip(), settings.JETON_INSTALLATION):
            raise ValidationError(_("Jeton incorrect."))
        return ""

    def clean(self):
        donnees = super().clean()
        if self.errors:  # sans le bon jeton, rien d'autre n'est examiné
            return donnees
        if donnees["mot_de_passe1"] != donnees["mot_de_passe2"]:
            self.add_error("mot_de_passe2", _("Les deux mots de passe diffèrent."))
            return donnees
        self.compte = Utilisateur(email=donnees["email"], prenom=donnees["prenom"], nom=donnees["nom"], is_active=True, is_superuser=True)
        try:
            password_validation.validate_password(donnees["mot_de_passe1"], self.compte)
        except ValidationError as erreur:
            self.add_error("mot_de_passe1", erreur)
        return donnees


class OrganisationForm(forms.ModelForm):
    fuseau = forms.ChoiceField(label=gettext_lazy("Fuseau horaire"), help_text=Instance._meta.get_field("fuseau").help_text)

    class Meta:
        model = Instance
        fields = ["nom", "langue", "fuseau"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["fuseau"].choices = [(nom, nom) for nom in fuseaux()]


class CalendrierForm(forms.Form):
    base = forms.BooleanField(
        label=gettext_lazy("Importer le calendrier de base"), label_suffix="", required=False, initial=True,
        help_text=gettext_lazy("Calendrier romain général et propre de France."),
    )
    aelf_auto = forms.BooleanField(
        label=gettext_lazy("Le comparer chaque jour avec AELF"), label_suffix="", required=False, initial=True,
        help_text=Instance._meta.get_field("aelf_auto").help_text,
    )


def page(request, etape, form, intro, **contexte):
    titres = {1: _("Compte administrateur"), 2: _("Organisation"), 3: _("Serveur d'e-mails"), 4: _("Calendrier liturgique"), 5: _("Installation terminée")}
    return render(request, "socle/installation.html", {"etape": etape, "titre": titres[etape], "form": form, "intro": intro, **contexte})


@login_not_required
@sensitive_post_parameters()
@never_cache
def compte(request):
    if not ouvert():
        raise Http404
    form = CompteForm(request.POST or None)
    if request.method == "POST" and not debit.refuser(request, form, "installation", ESSAIS) and form.is_valid():
        with transaction.atomic():
            Instance.objects.select_for_update().get()  # deux envois simultanés : le second attend, puis ne trouve plus l'assistant ouvert
            if Utilisateur.objects.exists():
                raise Http404
            nouveau = form.compte
            nouveau.set_password(form.cleaned_data["mot_de_passe1"])
            nouveau.save()
            nouveau.groups.add(*Group.objects.filter(name__in=[TECHNIQUE, MAITRE]))
            langue = get_language()  # celle du navigateur : la suite s'affiche dedans, et l'étape suivante permet d'en changer
            Instance.objects.update(langue=langue)
            traduire_depart(langue)
            journaliser(nouveau, gettext_lazy("Compte administrateur créé par l'assistant d'installation"), nouveau, niveau=Journal.Niveau.WARNING)
        login(request, nouveau)  # nouvelle session
        request.session[SESSION] = [nouveau.pk, time.time()]
        return redirect("installation_organisation")
    intro = _("Bienvenue. Saisissez le jeton d'installation, puis créez le compte administrateur : il aura tous les droits.")
    return page(request, 1, form, intro)


def reserve(vue):
    @wraps(vue)
    def garde(request):
        pk, heure = request.session.get(SESSION, (None, 0))
        if not request.user.is_superuser or pk != request.user.pk:
            raise Http404
        if time.time() - heure > DUREE:
            del request.session[SESSION]
            raise Http404
        return vue(request)

    return garde


@reserve
@never_cache
def organisation(request):
    form = OrganisationForm(request.POST or None, instance=Instance.objects.get())
    if form.is_valid():
        with transaction.atomic():
            traduire_depart(form.save().langue)
        return redirect("installation_email")
    return page(request, 2, form, _("Le nom de l'organisation s'affiche en haut des pages et dans les e-mails."))


@reserve
@sensitive_post_parameters()
@never_cache
def email(request):
    form = ServeurEmailForm(request.POST or None, reglage=ReglageEmail.charger())
    if form.is_valid():
        form.enregistrer()  # avant l'essai aussi : le mot de passe, jamais réaffiché, serait perdu
        action = request.POST.get("action")
        if action in ("tester", "envoyer"):
            essayer(request, form.reglage, action == "envoyer")
            return redirect("installation_email")
        return redirect("installation_calendrier")
    intro = _("Facultatif : sans serveur, aucun e-mail ne part. Un essai enregistre la saisie, mot de passe compris, même s'il échoue : corrigez-la alors, ou videz le champ Serveur puis cliquez sur « Continuer » (« Plus tard » n'enregistre rien). Tout se règle aussi plus tard dans Réglages › Serveur d'e-mails.")
    return page(request, 3, form, intro, plus_tard=reverse("installation_calendrier"))


@reserve
@never_cache
def calendrier(request):
    from planning.calendrier_aelf import base_vue, lancer_si_du
    from planning.calendrier_base import importer

    form = CalendrierForm(request.POST or None)
    if form.is_valid():
        Instance.objects.update(aelf_auto=form.cleaned_data["aelf_auto"])
        if form.cleaned_data["base"]:
            importer()
            base_vue()
            transaction.on_commit(lancer_si_du)
        return redirect("installation_fin")
    intro = _("Facultatif : les solennités, fêtes et mémoires s'affichent sur les offices. Tout se modifie ensuite dans Calendrier liturgique.")
    return page(request, 4, form, intro, plus_tard=reverse("installation_fin"))


@reserve
@never_cache
def fin(request):
    del request.session[SESSION]
    return page(request, 5, None, _("Votre instance est prête. Pour continuer :"))
