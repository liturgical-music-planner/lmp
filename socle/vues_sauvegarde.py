"""Réglages › Sauvegardes, réservés aux administrateurs : parcours de configuration, état, phrase secrète."""

import secrets
import time
from functools import wraps

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from . import nextcloud, sauvegarde
from .chiffrement import chiffrer
from .droits import journaliser
from .models import EmplacementSauvegarde, Journal, ReglageSauvegarde
from .views import onglets_reglages
from .vues_double_auth import MotDePasseForm

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # sans i, l, o, 0, 1 : la phrase se recopie à la main

ETAT_NEUF = {"reussie_le": None, "echec_le": None, "echec": "", "a_vider": False}  # autre dossier : l'état de l'ancien n'y vaut rien
ATTENTE = "nextcloud"  # clé de session : la demande de connexion en cours, jamais montrée


class EmplacementForm(MotDePasseForm):
    """Ajoute ou modifie un emplacement, après un essai réussi. Tel quel : le dossier du serveur, sans rien à saisir pour la connexion."""

    conservation_jours = forms.IntegerField(
        label=gettext_lazy("Conservation (jours)"), min_value=0, max_value=3650,
        help_text=gettext_lazy("Les sauvegardes plus anciennes sont effacées de cet emplacement. 0 : tout garder."),
    )
    attente = None  # demande de connexion à Nextcloud, voir NextcloudForm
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
        except sauvegarde.ErreurSauvegarde as e:
            raise forms.ValidationError(_("L'essai a échoué, rien n'a été enregistré : %s") % e)
        return donnees

    def enregistrer(self):
        EmplacementSauvegarde.objects.update_or_create(mode=self.actuel.mode, defaults=self.valeurs)


class WebDAVForm(EmplacementForm):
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
            champ.help_text = _("Laissez vide pour garder celui enregistré, si l'adresse et l'identifiant ne changent pas.")

    def connexion(self, donnees):
        valeurs = {"url": donnees["url"], "identifiant": donnees["identifiant"]}
        meme = valeurs == {"url": self.actuel.url, "identifiant": self.actuel.identifiant}
        if secret := donnees["mot_de_passe_destination"]:
            valeurs["mot_de_passe"] = chiffrer(secret)
        elif not meme:  # un mot de passe enregistré ne part jamais vers une autre adresse
            raise forms.ValidationError(_("L'adresse ou l'identifiant a changé : saisissez aussi le mot de passe du compte WebDAV."))
        if not meme:
            valeurs |= ETAT_NEUF
        return valeurs


class NextcloudForm(EmplacementForm):
    """L'adresse seule : l'accès s'obtient sur la page de Nextcloud (`attente`). Déjà raccordé, seule la conservation change ici."""

    url = forms.URLField(label=gettext_lazy("Adresse de votre Nextcloud (https)"), max_length=300, assume_scheme="https",
                         help_text=gettext_lazy("Par exemple https://nuage.exemple.org ou https://exemple.org/nextcloud."))
    reconnecter = forms.BooleanField(label=gettext_lazy("Me connecter de nouveau à Nextcloud (accès refusé, ou autre compte)"), required=False)
    field_order = ["url", "conservation_jours", "reconnecter", "mot_de_passe"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.actuel.url:
            self.initial["url"] = nextcloud.racine(self.actuel.url)
        else:
            del self.fields["reconnecter"]

    def connexion(self, donnees):
        return {"url": self.actuel.url, "identifiant": self.actuel.identifiant}

    def clean(self):
        donnees = self.cleaned_data
        if self.errors:
            return donnees
        try:
            if self.actuel.url and not donnees["reconnecter"] and nextcloud.racine(donnees["url"]) == self.initial["url"]:
                return super().clean()
            self.attente = nextcloud.demander(donnees["url"]) | {"conservation_jours": donnees["conservation_jours"]}
        except sauvegarde.ErreurSauvegarde as e:
            raise forms.ValidationError(_("La connexion n'a pas pu commencer, rien n'a été enregistré : %s") % e)
        return donnees


# Modes proposés, dans l'ordre d'affichage : formulaire et présentation. Un mode absent d'ici ne peut pas être ajouté.
MODES = {
    "local": (EmplacementForm, gettext_lazy("Un dossier du serveur, choisi à l'installation : rien d'autre à préparer. Attention : une panne du serveur emporterait aussi ces sauvegardes. Ajoutez si possible un second emplacement ailleurs.")),
    "nextcloud": (NextcloudForm, gettext_lazy("Votre espace Nextcloud, sur un autre serveur. Vous donnez son adresse, puis vous vous connectez sur sa page : aucun mot de passe Nextcloud à saisir ici. Un dossier réservé aux sauvegardes y est créé.")),
    "webdav": (WebDAVForm, gettext_lazy("Un espace de stockage en ligne, sur un autre serveur, joint par son adresse WebDAV. Pour Nextcloud, choisissez plutôt « Nextcloud » : c'est plus simple.")),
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
        try:
            e.liste = sauvegarde.lister(e)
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
    if form.is_valid():
        if form.attente:
            request.session[ATTENTE] = form.attente
            return redirect("reglages_sauvegardes_nextcloud")
        form.enregistrer()
        messages.success(request, _("%s : essai réussi, emplacement enregistré.") % emplacement)
        return redirect("reglages_sauvegardes" if reglage.cle else "reglages_sauvegardes_phrase")
    return etape(request, form, 2, str(emplacement), reglage, texte=texte, bouton=_("Continuer") if mode == "nextcloud" else _("Tester et enregistrer"))


def acces_garde():
    """Envois suspendus : une copie d'essai partage l'accès de la vraie instance, le révoquer la couperait."""
    return _("L'accès à Nextcloud n'a pas été révoqué, car une autre instance s'en sert peut-être. Si ce n'est pas le cas, retirez « %s » dans Nextcloud, Paramètres personnels › Sécurité.") % nextcloud.CLIENT


@never_cache
@administrateur
def nextcloud_connexion(request, reglage):
    """Seconde moitié de l'ajout de Nextcloud : le mot de passe du compte a été vérifié pour ouvrir la demande."""
    demande = request.session.get(ATTENTE)
    recommencer = redirect("reglages_sauvegardes_destination", mode="nextcloud")
    if not demande or time.time() - demande["heure"] > nextcloud.DUREE:
        request.session.pop(ATTENTE, None)
        messages.error(request, _("Aucune demande de connexion en cours, ou elle a expiré : recommencez."))
        return recommencer
    if request.method == "POST":
        try:
            nouveau = nextcloud.recevoir(demande)
        except sauvegarde.ErreurSauvegarde as e:  # la demande reste valable
            messages.error(request, _("Vérification impossible : %s") % e)
            return redirect("reglages_sauvegardes_nextcloud")
        if nouveau is None:
            messages.warning(request, _("Nextcloud n'a pas encore reçu votre autorisation. Terminez sur sa page, puis vérifiez de nouveau."))
            return redirect("reglages_sauvegardes_nextcloud")
        del request.session[ATTENTE]  # Nextcloud ne donne l'accès qu'une fois
        try:
            nextcloud.raccorder(nouveau)
        except sauvegarde.ErreurSauvegarde as e:
            messages.error(request, _("L'essai a échoué, rien n'a été enregistré : %s") % e)
            return recommencer
        ancien = EmplacementSauvegarde.objects.filter(mode="nextcloud").first()
        valeurs = {n: getattr(nouveau, n) for n in ("url", "identifiant", "mot_de_passe")} | {"conservation_jours": demande["conservation_jours"]}
        if not ancien or ancien.url != nouveau.url:
            valeurs |= ETAT_NEUF
        EmplacementSauvegarde.objects.update_or_create(mode="nextcloud", defaults=valeurs)
        messages.success(request, _("%s : essai réussi, emplacement enregistré.") % nouveau)
        if ancien and sauvegarde.suspension():
            messages.warning(request, _("Ancien accès : %s") % acces_garde())
        elif ancien and not nextcloud.revoquer(ancien):
            messages.warning(request, _("Ancien accès : %s") % nextcloud.avis_revocation())
        return redirect("reglages_sauvegardes" if reglage.cle else "reglages_sauvegardes_phrase")
    return etape(request, None, 2, _("Autoriser l'application dans Nextcloud"), reglage, connexion=demande["connexion"], bouton=_("J'ai autorisé, vérifier"))


@sensitive_post_parameters()
@never_cache
@administrateur
def retirer(request, reglage, mode):
    emplacement = get_object_or_404(EmplacementSauvegarde, mode=mode)
    form = MotDePasseForm(request.POST or None, compte=request.user)
    if form.is_valid():
        emplacement.delete()
        messages.success(request, _("%s : emplacement retiré. Ses sauvegardes n'ont pas été effacées.") % emplacement)
        if mode == "nextcloud" and sauvegarde.suspension():
            messages.warning(request, acces_garde())
        elif mode == "nextcloud" and not nextcloud.revoquer(emplacement):
            messages.warning(request, nextcloud.avis_revocation())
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
            sauvegarde.lancer("--nouvelle-phrase", phrase=form.cleaned_data["phrase"])
            journaliser(request.user, _("Phrase secrète des sauvegardes changée") if reglage.cle else _("Phrase secrète des sauvegardes définie"), reglage, niveau=Journal.Niveau.WARNING)
            messages.success(request, _("Sauvegarde lancée avec cette phrase : elle sera en service dès que la sauvegarde aura réussi. Actualisez la page dans un instant."))
            return redirect("reglages_sauvegardes")
    titre = _("Régénérer la phrase secrète") if reglage.cle else _("Phrase secrète et première sauvegarde")
    return etape(
        request, form, 3, titre, reglage, phrase=True, generee=generee, existantes=existantes, changement=bool(reglage.cle),
        bouton=_("Sauvegarder avec cette phrase"),
    )
