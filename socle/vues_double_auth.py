"""Pages de la double authentification : vérification à la connexion, réglage personnel, retrait par un administrateur."""

import hmac
import secrets
import time

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.views import LoginView
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from assistants.acces import retirer as retirer_assistants

from . import debit, demo
from . import double_auth as da
from .droits import journaliser
from .emails import mail_configure
from .forms import ConnexionForm, PastilleUnique
from .chiffrement import chiffrer, dechiffrer
from .langues import plus_tard
from .models import Instance, Journal, SecondFacteur, Utilisateur
from .views import compte_gerable, droit, formulaire

INFO, ALERTE = Journal.Niveau.INFO, Journal.Niveau.WARNING


class CodeForm(forms.Form):
    code = forms.CharField(
        label=gettext_lazy("Code"),
        max_length=30,
        widget=forms.TextInput(attrs={"autocomplete": "one-time-code", "inputmode": "numeric", "autofocus": True}),
    )


class MotDePasseForm(forms.Form):
    """Redemande le mot de passe de connexion, avec la même limite d'essais que la connexion."""

    mot_de_passe = forms.CharField(
        label=gettext_lazy("Votre mot de passe de connexion (pour confirmer)"), widget=forms.PasswordInput(attrs={"autocomplete": "current-password"})
    )

    def __init__(self, *args, compte, **kwargs):
        super().__init__(*args, **kwargs)
        self.compte = compte

    def clean_mot_de_passe(self):
        cle = da.cle_essais(self.compte, "mdp")
        if da.bloque(cle):
            raise ValidationError(_("Trop d'essais. Réessayez dans quelques minutes."))
        if not self.compte.check_password(self.cleaned_data["mot_de_passe"]):
            da.echec(cle, self.compte)
            raise ValidationError(_("Mot de passe incorrect."))
        cache.delete(cle)


class ActiverForm(MotDePasseForm):
    moyen = forms.ChoiceField(label=gettext_lazy("Moyen"), widget=PastilleUnique)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Sans envoi d'e-mails, ce moyen n'existe pas : le refuser ici le refuse aussi à qui forgerait la demande.
        self.fields["moyen"].choices = [c for c in SecondFacteur.Moyen.choices if mail_configure() or c[0] != da.EMAIL]
        self.fields["moyen"].initial = da.APPLICATION

    def clean_moyen(self):
        sf = du_compte_de(self.compte)
        if self.cleaned_data["moyen"] == da.EMAIL and sf and sf.email:
            raise ValidationError(_("Ce moyen est déjà actif."))
        return self.cleaned_data["moyen"]


def du_compte_de(compte):
    return SecondFacteur.objects.filter(utilisateur=compte).first()


def du_compte(request):
    return du_compte_de(request.user)


def neuf(request):
    """Verrouille la ligne du compte : un code (TOTP ou de secours) ne se consomme qu'une fois, même demandé en double."""
    return SecondFacteur.objects.select_for_update().filter(utilisateur=request.user).first()


# Connexion


class Connexion(LoginView):
    authentication_form = ConnexionForm

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | ({"demo": demo} if settings.DEMO else {})

    def form_valid(self, form):
        """Avec un second facteur, personne n'est connecté avant la vérification."""
        if da.requis(self.request, form.get_user()):
            return da.attendre(self.request, form.get_user(), self.get_success_url())
        return super().form_valid(form)


@login_not_required
@never_cache
def verification(request):
    etat = request.session.get("double_auth")
    compte = Utilisateur.objects.filter(pk=etat["pk"], is_active=True).first() if etat else None
    sf = SecondFacteur.objects.select_for_update().filter(utilisateur=compte).first() if compte else None
    if not sf or time.time() - etat["t"] > da.DUREE or not hmac.compare_digest(etat["hash"], compte.get_session_auth_hash()):
        request.session.pop("double_auth", None)
        messages.error(request, _("Cette vérification n'est plus valable. Le lien reçu par e-mail ne marche que dans le navigateur où la connexion a commencé : reconnectez-vous."))
        return redirect("connexion")
    cle = da.cle_essais(compte)
    if motif := da.bloque(cle):
        return da.refuser(request, motif)
    if request.method == "POST":
        if "renvoyer" in request.POST and sf.email:
            da.envoyer_code(request, compte, etat, manuel=True)
        elif debit.bloque(request):
            messages.error(request, _("Trop d'essais. Réessayez dans quelques minutes."))
        elif not (resultat := da.controler(compte, sf, etat, request.POST.get("code", ""))):
            da.echec(cle, compte)
            debit.echec(request)
            if motif := da.bloque(cle):
                return da.refuser(request, motif)
            messages.error(request, _("Code incorrect ou expiré."))
        else:
            request.session.pop("double_auth")
            cache.delete(cle)
            login(request, compte, backend=settings.AUTHENTICATION_BACKENDS[0])
            if resultat == "secours":
                restants = len(sf.secours)
                journaliser(compte, gettext_lazy("Code de secours utilisé"), compte, gettext_lazy("%d restant(s)") % restants, ALERTE)
                messages.warning(request, _("Code de secours utilisé : il vous en reste %d.") % restants)
            suivant = etat["next"]
            if not url_has_allowed_host_and_scheme(suivant, {request.get_host()}, request.is_secure()):
                suivant = resolve_url(settings.LOGIN_REDIRECT_URL)
            reponse = redirect(suivant)
            if request.POST.get("souvenir"):
                da.memoriser(reponse, compte, sf)
            return reponse
        request.session.modified = True  # `etat` a pu changer (code envoyé ou consommé)
        return redirect("verification" if "renvoyer" in request.POST else request.get_full_path())
    prerempli = request.GET.get("code", "")
    contexte = {"sf": sf, "secours": "backup" in request.GET, "autre": "other" in request.GET and "backup" not in request.GET, "prerempli": prerempli if prerempli.isdigit() and len(prerempli) == 6 else "", "envoye": "code" in etat}
    return render(request, "registration/verification.html", contexte)


# Réglage personnel


def double_auth(request):
    sf = du_compte(request)
    mode = Instance.objects.get().double_auth
    contexte = {"sf": sf, "obligatoire": da.exige(request.user, mode), "administrateur": request.user.is_superuser, "restants": len(sf.secours) if sf else 0, "email_possible": mail_configure()}
    return render(request, "socle/double_auth.html", contexte)


@never_cache
def activer(request):
    sf, mode = du_compte(request), Instance.objects.get().double_auth
    exigee = not da.en_regle(request.user, mode, bool(sf and sf.email), bool(sf and sf.application)) and request.user.is_superuser
    form = ActiverForm(request.POST or None, compte=request.user, initial={"moyen": da.APPLICATION if exigee else {"app": da.APPLICATION, "email": da.EMAIL}.get(request.GET.get("method"))})
    if not form.is_valid():
        if exigee:
            messages.info(request, _("En tant qu'administrateur, vous devez utiliser une application génératrice de codes : l'e-mail seul ne suffit pas."))
        return formulaire(request, form, _("Ajouter un moyen de double authentification"), "double_auth", bouton=_("Continuer"))
    etat = {"moyen": form.cleaned_data["moyen"], "t": time.time(), "remplace": bool(sf and sf.application)}
    if etat["moyen"] == da.APPLICATION:
        etat["secret"] = chiffrer(da.secret_neuf())  # la session est en base
    elif not da.envoyer_code(request, request.user, etat):
        return redirect("double_auth")
    request.session["double_auth_activation"] = etat
    return redirect("double_auth_confirmer")


@never_cache
def confirmer(request):
    """Le second facteur n'existe qu'après un premier code juste ; les codes de secours ne sont montrés que dans cette réponse."""
    etat, compte = request.session.get("double_auth_activation"), request.user
    secret = dechiffrer(etat.get("secret", "")) if etat else None
    if not etat or time.time() - etat["t"] > da.DUREE or etat["moyen"] == da.APPLICATION and secret is None:
        request.session.pop("double_auth_activation", None)
        messages.error(request, _("Cette activation a expiré. Recommencez."))
        return redirect("double_auth")
    prerempli = request.GET.get("code", "")
    if request.method == "GET" and etat["moyen"] == da.EMAIL and da.six_chiffres(prerempli):  # lien du message : rien ne se valide avant le bouton
        return render(request, "socle/double_auth_lien.html", {"code": prerempli, "jours": da.APPAREIL.days})
    form = CodeForm(request.POST or None)
    if form.is_valid():
        cle, code, pas = da.cle_essais(compte), da.normaliser(form.cleaned_data["code"]), 0
        if motif := da.bloque(cle):
            form.add_error("code", motif)
        else:
            if etat["moyen"] == da.EMAIL:
                bon = da.six_chiffres(code) and da.code_email_juste(compte, etat, code)
            else:
                pas = da.six_chiffres(code) and da.pas_valide(secret, code)
                bon = bool(pas)
            request.session.modified = True
            if not bon:
                da.echec(cle, compte)
                form.add_error("code", _("Code incorrect ou expiré."))
            else:
                request.session.pop("double_auth_activation")
                cache.delete(cle)
                codes = enregistrer(request, etat, pas)
                if codes:
                    reponse = kit(request, codes)
                else:
                    messages.success(request, _("Moyen enregistré. Vos codes de secours ne changent pas."))
                    reponse = redirect("accueil" if request.POST.get("lien") else "double_auth")
                if request.POST.get("souvenir"):
                    da.memoriser(reponse, request.user, du_compte(request))
                return reponse
    contexte = {"form": form, "moyen": etat["moyen"], "retour": resolve_url("double_auth")}
    if etat["moyen"] == da.APPLICATION:
        contexte |= {"qr": da.qr(da.adresse_application(compte, secret)), "secret": secret}
    return render(request, "socle/double_auth_confirmer.html", contexte)


def enregistrer(request, etat, pas):
    """Ajoute ou remplace un moyen. Le premier crée le kit, dont les codes de secours en clair sont renvoyés pour un affichage unique."""
    Utilisateur.objects.select_for_update().filter(pk=request.user.pk).first()  # deux premières activations simultanées : l'une attend l'autre
    sf, clairs, application = neuf(request), None, etat["moyen"] == da.APPLICATION
    if sf:
        if application:
            sf.secret, sf.dernier_pas, sf.application_depuis, sf.application_nom = etat["secret"], pas, timezone.now(), ""
        else:
            sf.email, sf.email_depuis = True, timezone.now()
        sf.save(update_fields=["secret", "dernier_pas", "email", "application_depuis", "application_nom", "email_depuis"])
        action = gettext_lazy("Moyen de double authentification changé") if application and etat.get("remplace") else gettext_lazy("Moyen de double authentification ajouté")
    else:
        clairs, empreintes = da.secours_neufs()
        SecondFacteur.objects.create(
            utilisateur=request.user, email=not application, secret=etat.get("secret", ""), dernier_pas=pas or 0, secours=empreintes, jeton=secrets.token_hex(16),
            email_depuis=None if application else timezone.now(), application_depuis=timezone.now() if application else None,
        )
        action = gettext_lazy("Double authentification activée")
    sf = du_compte(request)  # le rappel (et le délai) ne s'effacent que si le compte est en règle ; sinon, aucun nouveau délai
    if da.en_regle(request.user, Instance.objects.get().double_auth, sf.email, sf.application):
        request.double_auth_limite = None  # plus de rappel sur le kit, qui s'imprime
    moyen = SecondFacteur.Moyen(etat["moyen"]).label
    journaliser(request.user, action, request.user, moyen, INFO)
    da.avertir(request.user, plus_tard(lambda: _("%s.") % action))
    da.fermer_autres_sessions(request)
    return clairs


def kit(request, codes):
    reponse = render(request, "socle/kit.html", {"codes": codes, "retour": resolve_url("double_auth")})
    reponse["Cache-Control"] = "no-store"
    return reponse


@never_cache
def codes(request):
    if not du_compte(request):
        return redirect("double_auth")
    form = MotDePasseForm(request.POST or None, compte=request.user)
    if not form.is_valid():
        return formulaire(request, form, _("Nouveaux codes de secours"), "double_auth", bouton=_("Générer"))
    clairs, empreintes = da.secours_neufs()
    sf = neuf(request)
    sf.secours, sf.jeton = empreintes, secrets.token_hex(16)  # les anciens codes et appareils cessent de servir
    sf.save(update_fields=["secours", "jeton"])
    journaliser(request.user, gettext_lazy("Codes de secours régénérés"), request.user, niveau=INFO)
    da.avertir(request.user, _("Vos codes de secours ont été régénérés."))
    return kit(request, clairs)


def desactiver(request, moyen):
    """Retire un moyen ; retirer le dernier désactive la double authentification, sauf si elle est obligatoire."""
    sf = neuf(request)
    if not sf or not (sf.email if moyen == da.EMAIL else sf.application):
        return redirect("double_auth")
    email, application = sf.email and moyen != da.EMAIL, sf.application and moyen != da.APPLICATION
    if not da.en_regle(request.user, Instance.objects.get().double_auth, email, application):
        messages.error(request, _("Ce moyen est obligatoire pour votre compte.") if application or email else _("La double authentification est obligatoire pour votre compte."))
        return redirect("double_auth")
    nom = SecondFacteur.Moyen(moyen).label
    form = MotDePasseForm(request.POST or None, compte=request.user)
    if not form.is_valid():
        return formulaire(request, form, _("Retirer : %s") % nom, "double_auth", bouton=_("Retirer"))
    if email or application:
        sf.email, sf.secret = email, sf.secret if application else ""
        if not email:
            sf.email_depuis = None
        if not application:
            sf.application_depuis, sf.application_nom = None, ""
        sf.save(update_fields=["email", "secret", "email_depuis", "application_depuis", "application_nom"])
        journaliser(request.user, gettext_lazy("Moyen de double authentification retiré"), request.user, nom, ALERTE)
        da.avertir(request.user, _("Un moyen de double authentification a été retiré : %s.") % nom)
        messages.success(request, _("Moyen retiré."))
    else:
        sf.delete()
        journaliser(request.user, gettext_lazy("Double authentification désactivée"), request.user, niveau=ALERTE)
        da.avertir(request.user, _("Votre double authentification a été désactivée."))
        messages.success(request, _("Double authentification désactivée."))
    return redirect("double_auth")


@require_POST
def nommer(request):
    """Nom facultatif de l'application, pour son propre compte seulement."""
    sf = neuf(request)
    if sf and sf.application:
        sf.application_nom = request.POST.get("nom", "").strip()[:40]
        sf.save(update_fields=["application_nom"])
        messages.success(request, _("Nom enregistré."))
    return redirect("double_auth")


@require_POST
def oublier(request):
    if sf := neuf(request):
        sf.jeton = secrets.token_hex(16)
        sf.save(update_fields=["jeton"])
        da.fermer_autres_sessions(request)
        retirer_assistants(request.user)
        journaliser(request.user, gettext_lazy("Appareils mémorisés oubliés"), request.user, niveau=INFO)
        messages.success(request, _("Tous vos appareils sont oubliés et vos autres sessions fermées : un code sera redemandé à la prochaine connexion."))
    return redirect("double_auth")


# Administrateur


@require_POST
@droit("socle.attribuer_droits")
def retirer(request, pk):
    cible = compte_gerable(request, pk)
    if cible == request.user:
        raise PermissionDenied(_("Pour votre propre compte, utilisez la page « Double authentification »."))
    sf = get_object_or_404(SecondFacteur, utilisateur=cible)
    sf.delete()
    da.lever(cible)
    journaliser(request.user, gettext_lazy("Double authentification retirée"), cible, niveau=ALERTE)
    da.avertir(cible, gettext_lazy("Un administrateur a retiré votre double authentification."))
    messages.success(request, _("Double authentification retirée. Envoyez-lui un nouveau lien d'accès avec le bouton « Lien d'accès » : il choisira un nouveau mot de passe."))
    return redirect("utilisateurs")
