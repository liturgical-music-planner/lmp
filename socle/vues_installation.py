"""Assistant de premier lancement : ouvert tant que l'instance n'a aucun compte, protégé par un jeton.

Fermé dès le premier compte, définitivement : un compte n'est jamais supprimé (un départ l'anonymise), et une
instance dont tous les administrateurs sont désactivés garde donc les siens. Avant le compte, les réponses restent dans la
session, ouverte par le jeton ; ensuite, les étapes ne servent qu'à l'administrateur créé, dans la même session.
Une question par écran, dans le gabarit des assistants (socle/assistant.html).
"""

import shutil
import sys
import tempfile
import time
from functools import wraps
from pathlib import Path

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, password_validation
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, override
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters

from . import debit, sauvegarde
from .apps import MAITRE, TECHNIQUE
from .droits import journaliser
from .envois import suite_des_envois
from .fuseau import valides as fuseaux
from .langues import du_navigateur, traduire_depart
from .models import Instance, Journal, Utilisateur

ESSAIS = 10  # par heure et par adresse ; le jeton (96 bits) ne se devine pas, la limite freine seulement
PREPARATION = "installation_preparation"  # après le bon jeton : heure, puis réponses données avant la création du compte
SESSION = "installation"  # [pk de l'administrateur créé, heure] : lui seul voit les étapes suivantes
DUREE = 3600  # secondes : un navigateur laissé ouvert ne garde pas l'accès
RESTAURATION_MAX = 2048  # Mo ; au-delà, la commande `restore` sur le serveur


def ouvert():
    return not settings.DEMO and not Utilisateur.objects.exists()


def preparation(request):
    """Ce que la session a retenu depuis le bon jeton, ou None."""
    etat = request.session.get(PREPARATION)
    return etat if etat and time.time() - etat["heure"] < DUREE else None


def arret(request, statut, titre, message, **entetes):
    with override(du_navigateur(request) or settings.LANGUAGE_CODE):
        return HttpResponse(render_to_string("socle/arret.html", {"titre": titre, "message": message}), status=statut, headers=entetes)


def refus_d_envoi(request):
    """Avant de lire le fichier envoyé : sans le jeton ou la place, rien n'est écrit sur le disque."""
    if not preparation(request):
        return suite_des_envois(lambda _requete: redirect("installation"))(request)
    taille = int(request.META.get("CONTENT_LENGTH") or 0)
    if taille > (RESTAURATION_MAX + 1) * 1024 * 1024:  # 1 Mo de marge pour le reste du formulaire
        message = gettext_lazy("Ce fichier est trop gros pour être envoyé par le navigateur. Copiez-le sur le serveur, puis utilisez la commande de restauration.")
    # Le fichier reçu, sa copie, son contenu déchiffré, puis la base en clair.
    elif min(shutil.disk_usage(tempfile.gettempdir()).free, shutil.disk_usage(settings.MEDIA_ROOT).free) < 4 * taille:
        message = gettext_lazy("Il n'y a pas assez de place sur le serveur pour restaurer cette sauvegarde. Libérez-en, puis recommencez.")
    else:
        return None
    return arret(request, 413, gettext_lazy("Fichier refusé"), message)


def renvoi(get_response):
    """Tant que l'assistant est ouvert, toute page y mène (les fichiers statiques passent avant)."""

    def middleware(request):
        if not request.path_info.startswith(reverse("installation")):
            if ouvert():
                return redirect("installation")
        elif request.method == "POST" and request.path_info == reverse("installation_restauration") and ouvert():
            if refus := refus_d_envoi(request):
                return refus
        return get_response(request)

    return middleware


def fermee_pendant_restauration(get_response):
    """La base est en cours de remplacement, ou ne l'a été qu'en partie : aucune page ne doit la lire."""

    def middleware(request):
        if not Path(settings.MEDIA_ROOT, sauvegarde.FERMEE).exists():
            return get_response(request)
        with override(du_navigateur(request) or settings.LANGUAGE_CODE):
            message = sauvegarde.restauration_inachevee() or _("Rechargez la page dans un instant.")
        return arret(request, 503, gettext_lazy("Restauration en cours"), message, Refresh="15", **{"Retry-After": "15", "Cache-Control": "no-store"})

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


class JetonForm(forms.Form):
    jeton = forms.CharField(
        label=gettext_lazy("Jeton d'installation"), widget=forms.PasswordInput(attrs={"autocomplete": "off"}),
        help_text=gettext_lazy("Affiché dans les journaux du serveur au démarrage (docker compose logs app), ou variable JETON_INSTALLATION du fichier .env."),
    )

    def clean_jeton(self):
        if not constant_time_compare(self.cleaned_data["jeton"].strip(), settings.JETON_INSTALLATION):
            raise ValidationError(_("Jeton incorrect."))
        return ""


class IdentiteForm(forms.Form):
    prenom = forms.CharField(label=gettext_lazy("Prénom"), max_length=100, widget=forms.TextInput(attrs={"autocomplete": "given-name"}))
    nom = forms.CharField(label=gettext_lazy("Nom"), max_length=100, widget=forms.TextInput(attrs={"autocomplete": "family-name"}))


class EmailForm(forms.Form):
    email = forms.EmailField(label=gettext_lazy("E-mail"), max_length=254, widget=forms.EmailInput(attrs={"autocomplete": "email"}))


class MotDePasseForm(forms.Form):
    mot_de_passe1 = forms.CharField(
        label=gettext_lazy("Mot de passe"), strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=password_validation.password_validators_help_text_html(),
    )
    mot_de_passe2 = forms.CharField(
        label=gettext_lazy("Confirmation du mot de passe"), strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def __init__(self, *args, compte, **kwargs):
        super().__init__(*args, **kwargs)
        self.compte = compte

    def clean(self):
        donnees = super().clean()
        if self.errors:
            return donnees
        if donnees["mot_de_passe1"] != donnees["mot_de_passe2"]:
            self.add_error("mot_de_passe2", _("Les deux mots de passe diffèrent."))
            return donnees
        try:
            password_validation.validate_password(donnees["mot_de_passe1"], self.compte)
        except ValidationError as erreur:
            self.add_error("mot_de_passe1", erreur)
        return donnees


class RestaurationForm(forms.Form):
    fichier = forms.FileField(label=gettext_lazy("Fichier de sauvegarde"), widget=forms.FileInput(attrs={
        "accept": ".sauvegarde", "data-max": RESTAURATION_MAX,
        "data-trop": gettext_lazy("« NOM » dépasse MAX Mo. Copiez-le sur le serveur, puis utilisez la commande de restauration."),
    }), help_text=gettext_lazy("Un fichier « lmp-….sauvegarde ». Ne restaurez que vos propres sauvegardes."))
    phrase = forms.CharField(
        label=gettext_lazy("Phrase secrète des sauvegardes"), strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "off"}),
        help_text=gettext_lazy("Celle notée hors du serveur quand les sauvegardes ont été réglées."),
    )


class FuseauForm(forms.ModelForm):
    fuseau = forms.ChoiceField(label=gettext_lazy("Fuseau horaire"), help_text=Instance._meta.get_field("fuseau").help_text)

    class Meta:
        model = Instance
        fields = ["fuseau"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["fuseau"].choices = [(nom, nom) for nom in fuseaux()]


NomForm = forms.modelform_factory(Instance, fields=["nom"])
LangueForm = forms.modelform_factory(Instance, fields=["langue"])

PARCOURS = [f"installation_{etape}" for etape in ("jeton", "identite", "email", "mot_de_passe", "organisation", "langue", "fuseau")]


def page(request, titre, form=None, intro="", parcours=PARCOURS, **contexte):
    """Un écran de l'assistant ; sa place dans le parcours donne la progression et « Précédent »."""
    nom = request.resolver_match.url_name
    if nom in parcours:
        rang = parcours.index(nom)
        contexte |= {"rang": rang + 1, "total": len(parcours)}
        if nom != "installation_organisation":  # le compte est créé : on n'y revient pas
            contexte["precedent"] = reverse(parcours[rang - 1] if rang else "installation")
            if nom == "installation_restauration":
                contexte["precedent"] += "?restore"
    return render(request, "socle/installation.html", {"titre": titre, "form": form, "intro": intro, **contexte})


def saisie(request):
    return request.POST if request.method == "POST" else None


# Avant le compte


@login_not_required
@never_cache
def accueil(request):
    if not ouvert():
        raise Http404
    suite = reverse("installation_jeton")
    return page(request, _("Bienvenue"), intro=_("Que voulez-vous faire ?"), choix=[
        (suite, _("Nouvelle installation"), _("Créer le compte administrateur, puis nommer votre organisation.")),
        (f"{suite}?restore", _("Restaurer une sauvegarde"), _("Retrouver une instance existante, avec ses comptes et ses fichiers.")),
    ])


@login_not_required
@sensitive_post_parameters()
@never_cache
def jeton(request):
    if not ouvert():
        raise Http404
    restaurer = "restore" in request.GET
    form = JetonForm(saisie(request))
    if request.method == "POST" and not debit.refuser(request, form, "installation", ESSAIS) and form.is_valid():
        request.session.cycle_key()
        request.session[PREPARATION] = {"heure": time.time()}
        return redirect("installation_restauration" if restaurer else "installation_identite")
    intro = _("Il prouve que vous avez accès au serveur. Ne le partagez jamais.")
    return page(request, _("Quel est le jeton d'installation ?"), form, intro, RESTAURATION if restaurer else PARCOURS)


def avant_compte(vue):
    """Seulement tant qu'aucun compte n'existe, et après le bon jeton."""

    @wraps(vue)
    def garde(request):
        if not ouvert():
            raise Http404
        if not (etat := preparation(request)):
            return redirect("installation")
        return vue(request, etat)

    return login_not_required(sensitive_post_parameters()(never_cache(garde)))


RESTAURATION = ["installation_jeton", "installation_restauration"]


@avant_compte
@transaction.non_atomic_requests  # la base est remplacée sous cette page
def restauration(request, etat):
    form = RestaurationForm(saisie(request), request.FILES or None)
    if request.method == "POST" and not debit.refuser(request, form, "restauration", ESSAIS) and form.is_valid():
        try:
            sauvegarde.restaurer_instance_neuve(form.cleaned_data["fichier"], form.cleaned_data["phrase"])
        except sauvegarde.ErreurSauvegarde as e:
            if Path(settings.MEDIA_ROOT, sauvegarde.FERMEE).exists():  # à reprendre sur le serveur : toute page le dit
                return redirect("installation")
            if not ouvert():  # un compte a été créé entre-temps
                raise Http404 from None
            form.add_error(None, str(e))
        else:
            # La session d'avant n'existe plus dans cette base : ne rien y écrire.
            journaliser(gettext_lazy("Sans compte"), gettext_lazy("Sauvegarde restaurée par l'assistant d'installation"), gettext_lazy("Instance"), niveau=Journal.Niveau.CRITICAL)
            messages.success(request, _("Sauvegarde restaurée. Connectez-vous avec un compte de cette sauvegarde. Les envois de sauvegardes sont suspendus : un administrateur les reprend dans Réglages › Sauvegardes. Les effacements et anonymisations faits à la main après la date de la sauvegarde sont à refaire."))
            return redirect("connexion")
    intro = _("Les comptes, les réglages et les fichiers de la sauvegarde remplaceront cette instance vide. Cela peut prendre plusieurs minutes. Gardez la CLE_SECRETE de l'ancien fichier .env : sans elle, les mots de passe des services et la double authentification par application sont perdus.")
    return page(request, _("Quelle sauvegarde restaurer ?"), form, intro, RESTAURATION, suivant=_("Restaurer"))


@avant_compte
def identite(request, etat):
    form = IdentiteForm(saisie(request), initial=etat.get("identite"))
    if form.is_valid():
        request.session[PREPARATION] = etat | {"identite": form.cleaned_data}
        return redirect("installation_email")
    return page(request, _("Comment vous appelez-vous ?"), form, _("Votre compte sera administrateur : il aura tous les droits."))


@avant_compte
def email(request, etat):
    form = EmailForm(saisie(request), initial={"email": etat.get("email")})
    if form.is_valid():
        request.session[PREPARATION] = etat | form.cleaned_data
        return redirect("installation_mot_de_passe")
    return page(request, _("Quelle est votre adresse e-mail ?"), form, _("Elle servira à vous connecter."))


@avant_compte
def mot_de_passe(request, etat):
    for cle in ("identite", "email"):
        if cle not in etat:
            return redirect(f"installation_{cle}")
    nouveau = Utilisateur(email=etat["email"], **etat["identite"], is_active=True, is_superuser=True)
    form = MotDePasseForm(saisie(request), compte=nouveau)
    if form.is_valid():
        with transaction.atomic():
            Instance.objects.select_for_update().get()  # deux envois simultanés : le second attend, puis ne trouve plus l'assistant ouvert
            if Utilisateur.objects.exists():
                raise Http404
            nouveau.set_password(form.cleaned_data["mot_de_passe1"])
            nouveau.save()
            nouveau.groups.add(*Group.objects.filter(name__in=[TECHNIQUE, MAITRE]))
            langue = get_language()  # celle du navigateur : la suite s'affiche dedans, et une étape suivante permet d'en changer
            Instance.objects.update(langue=langue)
            traduire_depart(langue)
            journaliser(nouveau, gettext_lazy("Compte administrateur créé par l'assistant d'installation"), nouveau, niveau=Journal.Niveau.WARNING)
        del request.session[PREPARATION]
        login(request, nouveau)  # nouvelle session
        request.session[SESSION] = [nouveau.pk, time.time()]
        return redirect("installation_organisation")
    return page(request, _("Quel mot de passe voulez-vous ?"), form, _("Le compte administrateur sera créé à cette étape."), suivant=_("Créer le compte"))


# Après le compte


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
    form = NomForm(saisie(request), instance=Instance.objects.get())
    if form.is_valid():
        form.save()
        return redirect("installation_langue")
    return page(request, _("Comment s'appelle votre organisation ?"), form, _("Ce nom s'affiche en haut des pages et dans les e-mails."))


@reserve
@never_cache
def langue(request):
    form = LangueForm(saisie(request), instance=Instance.objects.get())
    if form.is_valid():
        with transaction.atomic():
            traduire_depart(form.save().langue)
        return redirect("installation_fuseau")
    return page(request, _("Dans quelle langue afficher l'application ?"), form)


@reserve
@never_cache
def fuseau(request):
    form = FuseauForm(saisie(request), instance=Instance.objects.get())
    if form.is_valid():
        form.save()
        return redirect("installation_fin")
    return page(request, _("Quel est votre fuseau horaire ?"), form)


@never_cache
def fin(request):
    """Ferme les étapes ; rechargée, la même page revient : elle ne contient que deux liens."""
    if not request.user.is_superuser:
        raise Http404
    request.session.pop(SESSION, None)
    return page(request, _("Votre instance est prête."), intro=_("Il reste à la configurer : serveur d'e-mails, sauvegardes, calendrier liturgique, lieux et offices."), choix=[
        (reverse("assistant"), _("Configurer l'instance"), _("Répondre à quelques questions sur vos habitudes.")),
        (reverse("accueil"), _("Plus tard"), _("Aller à l'accueil. L'assistant reste dans les réglages.")),
    ])
