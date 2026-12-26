from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import views as auth
from django.contrib.auth.decorators import login_not_required, permission_required
from django.contrib.auth.models import Group, Permission
from django.contrib.messages.views import SuccessMessageMixin
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import ProtectedError, Q, QuerySet
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.urls import reverse, reverse_lazy
from django.utils.timezone import now
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import override
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .double_auth import ChangementForm, ChoixForm, avertir
from .annuaire import fiches as annuaire_fiches, rechercher, sans
from .droits import catalogue, code, dernier_administrateur, ecarts, journaliser, par_categorie, peut_gerer
from .emails import MODELES, apercu, composer, envoyer_compte, envoyer_message, exemple, mail_configure
from . import debit, depart, donnees, export, versions
from .forms import DESCRIPTIONS, MOTS_CLES, RUBRIQUES, DroitsForm, EmailsForm, ImageForm, LieuForm, ModeleForm, NomPrenomForm, OubliForm, ProfilForm, ServeurEmailForm, UtilisateurForm, effacer_logo
from .liens import chemin_acces, generateur
from .langues import langue_de, plus_tard
from .models import ImageMediatheque, Instance, Journal, Lieu, ReglageEmail, SecondFacteur, Utilisateur, trier


def droit(nom):
    return permission_required(nom, raise_exception=True)


def formulaire(request, form, titre, retour, gabarit="socle/formulaire.html", bouton=""):
    return render(request, gabarit, {"form": form, "titre": titre, "retour": resolve_url(retour), "bouton": bouton})


def retour_fiche(request, pk):
    """Adresse de la fiche d'un compte, ou l'accueil sans le droit de la voir."""
    return reverse("utilisateur_voir", args=[pk]) if request.user.has_perm("socle.voir_utilisateurs") else reverse("accueil")


def supprimer(request, objet, retour, detail=""):
    """Demande confirmation, puis supprime ; refuse si l'objet sert encore ailleurs ou appartient au passé."""
    if getattr(objet, "est_passe", False):
        messages.error(request, _("« %s » est passé : il ne se supprime plus.") % objet)
        return redirect(retour)
    if request.method == "POST":
        try:
            objet.delete()
        except ProtectedError:
            messages.error(request, _("« %s » est encore utilisé : suppression impossible.") % objet)
        return redirect(retour)
    return render(request, "socle/supprimer.html", {"objet": objet, "retour": resolve_url(retour), "detail": detail})


def ranger(request, modele, retour):
    """Nouvel ordre d'une liste (`ordre` : ses identifiants). Un élément ajouté entre-temps ailleurs reste à la fin.

    `modele` : un modèle, ou un queryset quand la liste n'en est qu'une partie."""
    base = modele if isinstance(modele, QuerySet) else modele.objects.all()
    modele = base.model
    avant = list(base)
    recus = {pk: n for n, pk in enumerate(request.POST.getlist("ordre"))}
    apres = sorted(avant, key=lambda o: recus.get(str(o.pk), len(recus)))
    if apres != avant:
        for n, objet in enumerate(apres, 1):
            objet.ordre = n
        modele.objects.bulk_update(apres, ["ordre"])
        noms = ", ".join(str(o) for o in apres)
        action = _("Nouvel ordre : %s") % modele._meta.verbose_name
        journaliser(request.user, action, noms, "", Journal.Niveau.DEBUG, modele._meta.app_label)
    return redirect(retour)


# Mots de passe


OUBLIS_MAX = 10  # par adresse IP et par quart d'heure


class MotDePasseOublie(SuccessMessageMixin, auth.PasswordResetView):
    template_name = "registration/oubli.html"
    email_template_name = "registration/oubli_email.txt"
    form_class = OubliForm
    subject_template_name = "registration/oubli_sujet.txt"
    success_url = reverse_lazy("connexion")
    token_generator = generateur
    success_message = gettext_lazy("Si un compte actif existe avec cet email, un lien vient d'être envoyé.")

    def form_valid(self, form):
        if debit.compter(self.request, "oubli", 15 * 60) > OUBLIS_MAX:
            form.add_error(None, _("Trop de demandes depuis votre connexion Internet. Réessayez dans un quart d'heure."))
            return self.form_invalid(form)
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        return super().get_context_data(smtp=mail_configure(), **kwargs)


class ChoixMotDePasse(SuccessMessageMixin, auth.PasswordResetConfirmView):
    template_name = "registration/choix.html"
    form_class = ChoixForm
    token_generator = generateur
    success_url = reverse_lazy("connexion")
    success_message = gettext_lazy("Mot de passe enregistré. Vous pouvez vous connecter.")


class ChangementMotDePasse(SuccessMessageMixin, auth.PasswordChangeView):
    form_class = ChangementForm
    template_name = "socle/formulaire.html"
    success_url = reverse_lazy("profil")
    success_message = gettext_lazy("Mot de passe modifié.")
    extra_context = {"titre": gettext_lazy("Changer de mot de passe"), "retour": reverse_lazy("profil")}


# Pages personnelles


def retenir(request):
    """Retient la page affichée : c'est là que ramène le bouton de retour d'un office."""
    if request.session.get("retour") != request.get_full_path():
        request.session["retour"] = request.get_full_path()


def notifications(request):
    """Ouvrir une notification la marque comme lue ; les afficher ne change rien."""
    retenir(request)
    toutes = request.user.notification_set.all()
    non_lues = request.GET.get("view") == "unread"
    contexte = {
        "page": Paginator(toutes.filter(lue=False) if non_lues else toutes, 50).get_page(request.GET.get("page")),
        "seulement_non_lues": non_lues,
        "derniere": toutes.first(),
    }
    return render(request, "socle/notifications.html", contexte)


@never_cache
def notifications_nouvelles(request):
    """Sondage léger du bandeau : ce qui est arrivé après la notification `after` (numéro), sans rien marquer comme lu."""
    apres = request.GET.get("after", "")
    nouvelles = request.user.notification_set.filter(pk__gt=int(apres) if apres.isdecimal() and len(apres) < 19 else 0).order_by("-pk")
    derniere = nouvelles.first()
    return JsonResponse({"n": nouvelles.count(), "pk": derniere.pk if derniere else 0, "texte": derniere.texte.split("\n")[0] if derniere else ""})


def retour_notifications(request):
    retour = request.session.get("retour") or ""
    return redirect(retour if retour.startswith(str(reverse_lazy("notifications"))) else "notifications")


def notification_ouvrir(request, pk):
    objet = get_object_or_404(request.user.notification_set, pk=pk)
    request.user.notification_set.filter(pk=pk).update(lue=True)
    return redirect(objet.lien or "notifications")


@require_POST
def notification_agir(request, pk):
    objet = request.user.notification_set.filter(pk=pk)
    if request.POST.get("geste") == "supprimer":
        objet.delete()
    else:
        objet.update(lue=request.POST.get("geste") == "lue")
    return retour_notifications(request)


@require_POST
def notifications_tout(request):
    """Jusqu'à la plus récente affichée : une notification arrivée entre-temps n'est ni lue ni supprimée sans avoir été vue."""
    jusqua = request.POST.get("jusqua", "")
    toutes = request.user.notification_set.filter(pk__lte=jusqua if jusqua.isdecimal() and len(jusqua) < 19 else 0)
    if request.POST.get("geste") == "supprimer":
        toutes.delete()
    elif request.POST.get("geste") == "lue":
        toutes.update(lue=True)
    return retour_notifications(request)


def profil(request):
    form = ProfilForm(request.POST or None, instance=request.user)
    if form.is_valid():
        form.save()
        messages.success(request, _("Profil enregistré."))
        return redirect("profil")
    accordes = request.user.get_all_permissions()
    droits = par_categorie((p, _(p.name)) for p in catalogue() if code(p) in accordes)
    return render(request, "socle/profil.html", {"form": form, "droits": droits})


@login_not_required
def page_legale(request, cle):
    titres = {"mentions": _("Mentions légales"), "donnees": _("Données personnelles"), "cookies": _("Cookies")}
    instance = Instance.objects.get()
    texte = getattr(instance, donnees.PAGES[cle])
    return render(request, "socle/page_legale.html", {"cle": cle, "titre": titres[cle], "texte": texte, "durees": donnees.durees(instance) if cle == "donnees" else []})


def accord(request):
    suite = request.GET.get("next")
    suite = suite if url_has_allowed_host_and_scheme(suite, {request.get_host()}, request.is_secure()) else reverse("accueil")
    if request.method == "POST":
        request.user.accord_donnees_le = now()
        request.user.save(update_fields=["accord_donnees_le"])
        return redirect(suite)
    instance = Instance.objects.get()
    return render(request, "socle/accord.html", {"titre": _("Utilisation de vos données"), "texte": instance.donnees_texte, "durees": donnees.durees(instance)})


@require_POST
def accord_retirer(request):
    request.user.accord_donnees_le = None
    request.user.save(update_fields=["accord_donnees_le"])
    messages.success(request, _("Accord retiré. Il vous sera redemandé si l'organisation l'exige ; contactez-la pour effacer vos données."))
    return redirect("profil")


def identite(request):
    form = NomPrenomForm(request.POST or None, instance=request.user)
    if form.is_valid():
        form.save()
        return redirect(request.GET.get("next") if url_has_allowed_host_and_scheme(request.GET.get("next"), {request.get_host()}, request.is_secure()) else "accueil")
    return render(request, "socle/formulaire.html", {"form": form, "retour": reverse("deconnexion"), "bouton": _("Continuer")})


# Utilisateurs


def compte_gerable(request, pk):
    cible = get_object_or_404(Utilisateur, pk=pk)
    if not peut_gerer(request.user, cible):
        raise PermissionDenied(_("Cette personne a des droits que vous n'avez pas."))
    return cible


@droit("socle.voir_utilisateurs")
def utilisateurs(request):
    q = request.GET.get("q", "").strip()
    liste = Utilisateur.objects.select_related("second_facteur").prefetch_related("groups", "competences")
    for mot in q.split():
        liste = liste.filter(Q(nom__icontains=mot) | Q(prenom__icontains=mot) | Q(email__icontains=mot))
    return render(request, "socle/utilisateurs.html", {"utilisateurs": trier(liste), "q": q})


@droit("socle.voir_utilisateurs")
def utilisateur_voir(request, pk):
    """Consultation d'une personne : toutes les actions sur son compte, chacune avec son droit."""
    return render(request, "socle/utilisateur.html", {"u": get_object_or_404(Utilisateur, pk=pk), "retour": reverse("utilisateurs")})


@droit("socle.voir_annuaire")
def annuaire(request):
    q = request.GET.get("q", "").strip()
    urls = {url: cle for cle, url in TYPES_ANNUAIRE.items()}
    types = [urls[t] for t in request.GET.getlist("types") if t in urls]
    fiches, disponibles = annuaire_fiches(request.user)
    fiches = [f for f in fiches if (not types or set(types) & set(f["types"])) and rechercher(q, f)]
    return render(request, "socle/annuaire.html", {"fiches": fiches, "q": q, "types": [TYPES_ANNUAIRE[t] for t in types], "disponibles": [(TYPES_ANNUAIRE[c], libelle) for c, libelle in disponibles]})


@droit("socle.creer_utilisateur")
def utilisateur_creer(request):
    form = UtilisateurForm(request.POST or None)
    if form.is_valid():
        compte = form.save(commit=False)
        compte.set_unusable_password()
        compte.save()
        journaliser(request.user, gettext_lazy("Compte créé"), compte, compte.email)
        messages.success(request, _("Compte créé. Attribuez ses droits, puis transmettez un lien d'accès."))
        return redirect("utilisateurs" if request.user.has_perm("socle.voir_utilisateurs") else "accueil")
    return formulaire(request, form, _("Nouvel utilisateur"), "utilisateurs")


@droit("socle.modifier_utilisateur")
def utilisateur_modifier(request, pk):
    cible = compte_gerable(request, pk)
    form = UtilisateurForm(request.POST or None, instance=cible)
    if form.is_valid() and "email" in form.changed_data:
        # Les codes partiraient à la nouvelle adresse : la changer revient à retirer la double authentification.
        if SecondFacteur.objects.filter(utilisateur=cible, email=True).exists():
            if cible == request.user:
                if cible.second_facteur.application:
                    form.add_error("email", _("Vos codes arrivent aussi à cette adresse : retirez d'abord le moyen e-mail dans « Double authentification »."))
                else:
                    form.add_error("email", _("Vos codes arrivent à cette adresse : ajoutez d'abord une application, puis retirez le moyen e-mail."))
            elif not request.user.has_perm("socle.attribuer_droits"):
                form.add_error("email", _("Cette personne reçoit ses codes à cette adresse : il faut le droit « Attribuer des droits » pour la changer."))
    if form.is_valid():
        form.save()
        if "email" in form.changed_data:
            journaliser(request.user, gettext_lazy("Email modifié"), cible, f"{form.initial['email']} → {cible.email}", niveau=Journal.Niveau.WARNING)
            if not request.user.is_superuser or cible == request.user:  # un administrateur qui change l'adresse d'autrui : pas d'avis
                avertir(
                    cible, gettext_lazy("L'adresse e-mail de votre compte a été modifiée."),
                    gettext_lazy("Changement de l'adresse e-mail de votre compte"), adresse=form.initial["email"],
                )
        messages.success(request, _("Modifications enregistrées."))
        return redirect(retour_fiche(request, pk))
    return formulaire(request, form, _("Modifier un utilisateur"), retour_fiche(request, pk))


@require_POST
@droit("socle.desactiver_utilisateur")
def utilisateur_activer(request, pk):
    cible = compte_gerable(request, pk)
    if cible == request.user:
        raise PermissionDenied(_("Vous ne pouvez pas désactiver votre propre compte."))
    retour = redirect("utilisateur_voir", pk) if request.POST.get("voir") else redirect("utilisateurs")
    cible.is_active = request.POST.get("actif") == "1"
    if not cible.is_active and dernier_administrateur(cible):
        messages.error(request, _("Il faut au moins un administrateur actif : nommez-en un autre avant de désactiver celui-ci."))
        return retour
    cible.save(update_fields=["is_active"])
    journaliser(request.user, gettext_lazy("Compte réactivé") if cible.is_active else gettext_lazy("Compte désactivé"), cible, niveau=Journal.Niveau.WARNING)
    return retour


def envoyer_lien(request, email, corps, lien, libelle, langue):
    try:
        with override(langue):
            envoyer_compte("acces", email, _("Votre accès"), str(corps), lien, str(libelle))
        messages.success(request, _("Lien envoyé par email."))
    except OSError:  # comprend les erreurs SMTP
        messages.error(request, _("L'envoi a échoué : copiez le lien à la main."))


@require_POST
@droit("socle.generer_lien")
def utilisateur_lien(request, pk):
    cible = compte_gerable(request, pk)
    if not cible.is_active:
        raise PermissionDenied(_("Ce compte est désactivé."))
    lien = request.build_absolute_uri(chemin_acces(cible))
    journaliser(request.user, gettext_lazy("Lien d'accès généré"), cible, niveau=Journal.Niveau.WARNING)
    if "envoyer" in request.POST and mail_configure():
        corps = plus_tard(lambda: _("Bonjour,\n\nChoisissez votre mot de passe avec ce lien, valable 3 jours :\n%s") % lien)
        envoyer_lien(request, cible.email, corps, lien, gettext_lazy("Choisir mon mot de passe"), langue_de(cible))
    contexte = {
        "cible": cible,
        "lien": lien,
        "texte": _("Ce lien permet de choisir un mot de passe. Il est valable 3 jours, une seule fois."),
        "retour": resolve_url("utilisateurs"),
        "smtp": mail_configure(),
    }
    return render(request, "socle/lien.html", contexte)


@droit("socle.attribuer_droits")
def utilisateur_droits(request, pk):
    cible = compte_gerable(request, pk)
    form = DroitsForm(request.POST or None, cible=cible, acteur=request.user)
    if form.is_valid():
        if form.changed_data:
            form.save()
            journaliser(request.user, gettext_lazy("Droits modifiés"), cible, form.detail(), niveau=Journal.Niveau.WARNING)
        messages.success(request, _("Droits enregistrés."))
        return redirect(retour_fiche(request, pk))
    return render(request, "socle/droits.html", {"form": form, "cible": cible, "retour": retour_fiche(request, pk)})


def telecharger(request, personne):
    """Le droit est vérifié par l'appelant ; chaque export est inscrit, y compris celui de ses propres données."""
    journaliser(request.user, gettext_lazy("Export des données d'une personne"), f"{personne._meta.verbose_name} n° {personne.pk}", niveau=Journal.Niveau.WARNING)
    reponse = HttpResponse(export.exporter(personne), content_type="application/json; charset=utf-8")
    reponse["Content-Disposition"] = f'attachment; filename="donnees-{personne._meta.model_name}-{personne.pk}.json"'
    return reponse


@require_POST
@droit("socle.exporter_donnees")
def export_compte(request, pk):
    return telecharger(request, compte_gerable(request, pk))


@require_POST
@droit("socle.exporter_donnees")
def export_exterieur(request, pk):
    return telecharger(request, get_object_or_404(apps.get_model("planning", "Exterieur"), pk=pk))


@require_POST
def export_profil(request):
    return telecharger(request, request.user)


# Modèles de droits


@droit("socle.gerer_modeles")
def modeles(request):
    return render(request, "socle/modeles.html", {"modeles": Group.objects.order_by("name").prefetch_related("permissions")})


def appliquer_au_modele(modele, avant, comptes):
    """Reporte sur ces comptes ce que la modification a changé dans le modèle (droits et fonctions), sans toucher au reste de leurs droits."""
    from planning.models import synchroniser  # module chargé à la demande

    apres = set(modele.permissions.all())
    for compte in comptes:
        gardes = set(Permission.objects.filter(group__in=compte.groups.exclude(pk=modele.pk)))  # un autre de ses modèles les donne encore
        compte.user_permissions.add(*(apres - avant))
        compte.user_permissions.remove(*(avant - apres - gardes))
        synchroniser(compte)


@droit("socle.gerer_modeles")
def modele_editer(request, pk=None):
    modele = get_object_or_404(Group, pk=pk) if pk else None
    form = ModeleForm(request.POST or None, instance=modele, acteur=request.user)
    if form.is_valid():
        comptes = list(trier(modele.user_set.all())) if modele else []
        gerables = {c.pk for c in comptes if peut_gerer(request.user, c)}
        if comptes and "appliquer" not in request.POST and set(form.changed_data) - {"name"}:
            # Les droits d'un compte lui sont propres : un modèle modifié ne change que les futures attributions, sauf accord ici.
            champs = [(n, v) for n, valeurs in request.POST.lists() for v in valeurs if n != "csrfmiddlewaretoken"]
            lignes = [(c, ecarts(c), c.pk in gerables) for c in comptes]
            contexte = {"lignes": lignes, "n": sum(not e and g for c, e, g in lignes), "champs": champs, "retour": resolve_url("modeles")}
            return render(request, "socle/modele_appliquer.html", contexte)
        avant = set(modele.permissions.all()) if modele else set()
        form.save()
        retenus = [c for c in comptes if c.pk in gerables and str(c.pk) in request.POST.getlist("comptes")] if request.POST.get("appliquer") == "1" else []
        appliquer_au_modele(form.instance, avant, retenus)
        if form.changed_data:
            detail = form.detail() + (_(" ; appliqué à : %s") % ", ".join(map(str, retenus)) if retenus else "")
            journaliser(request.user, gettext_lazy("Modèle de droits enregistré"), form.instance, detail, niveau=Journal.Niveau.WARNING)
        messages.success(request, _("Modèle enregistré."))
        return redirect("modeles")
    return formulaire(request, form, _("Modèle de droits"), "modeles", "socle/modele.html")


@droit("socle.gerer_modeles")
def modele_supprimer(request, pk):
    modele = get_object_or_404(Group, pk=pk)
    if not {code(p) for p in modele.permissions.select_related("content_type")} <= request.user.get_all_permissions():
        raise PermissionDenied(_("Ce modèle contient des droits que vous n'avez pas."))
    if request.method == "POST":
        noms = ", ".join(str(u) for u in modele.user_set.all())
        journaliser(request.user, gettext_lazy("Modèle de droits supprimé"), modele, noms, niveau=Journal.Niveau.WARNING)
        modele.delete()
        return redirect("modeles")
    detail = _("%d personne(s) perdront les droits de ce modèle.") % modele.user_set.count()
    return render(request, "socle/supprimer.html", {"objet": modele, "detail": detail, "retour": resolve_url("modeles")})


# Valeurs vues dans l'adresse (anglais) pour les clés internes.
MODULES_URL = {"core": "socle", "planning": "planning", "songs": "repertoire", "organs": "orgues", "assistants": "assistants"}
URL_MODULES = {interne: url for url, interne in MODULES_URL.items()}
TRIS = {"level": "niveau", "user": "acteur"}
TYPES_ANNUAIRE = {"utilisateur": "user", "exterieur": "guest", "facteur": "builder", "signalement": "reporter", "demandeur": "requester"}


@droit("socle.voir_journal")
def journal(request):
    """`level` : celui-ci et les plus graves, jamais sous celui qui s'enregistre. `sort` : une colonne, « - » devant pour l'ordre inverse."""
    liste = Journal.objects.all()
    q, module = request.GET.get("q", "").strip()[:200], MODULES_URL.get(request.GET.get("module", ""), "")
    seuil, tri = Instance.objects.get().journal_niveau, request.GET.get("sort", "-date")
    niveaux = [(valeur, nom) for valeur, nom in Journal.Niveau.choices if valeur >= seuil]
    niveau = next((valeur for valeur, _nom in niveaux if str(valeur) == request.GET.get("level")), seuil)
    for mot in q.split():
        liste = liste.filter(Q(acteur__icontains=mot) | Q(action__icontains=mot) | Q(cible__icontains=mot) | Q(detail__icontains=mot))
    if module:
        liste = liste.filter(module=module)
    liste = liste.filter(niveau__gte=niveau)
    colonnes = {"date": _("Date"), "level": _("Niveau"), "user": _("Utilisateur"), "module": _("Module")}
    if tri.removeprefix("-") not in colonnes:
        tri = "-date"
    filtres = request.GET.copy()
    for nom in ("page", "sort"):
        filtres.pop(nom, None)
    contexte = {
        "page": Paginator(liste.order_by(("-" if tri.startswith("-") else "") + TRIS.get(tri.removeprefix("-"), tri.removeprefix("-")), "-date", "-pk"), 100).get_page(request.GET.get("page")),
        "q": q,
        "module": module,
        "modules": [(URL_MODULES[m], apps.get_app_config(m).titre) for m in settings.MODULES],
        "niveau": niveau,
        "niveaux": niveaux,
        "tri": tri,
        # Cliquer sur la colonne déjà triée inverse son ordre ; la gravité commence par le plus grave.
        "colonnes": [
            (cle, titre, f"-{cle}" if tri == cle or cle in ("date", "level") and tri != f"-{cle}" else cle)
            for cle, titre in colonnes.items()
        ],
        "filtres": filtres.urlencode(),
    }
    contexte["module"] = URL_MODULES.get(module, "")
    noms = {m: apps.get_app_config(m).titre for m in settings.MODULES}
    for ligne in contexte["page"]:
        ligne.nom_module = noms.get(ligne.module, ligne.module)
    return render(request, "socle/journal.html", contexte)


# Réglages


def cartes_reglages(utilisateur):
    """[(nom d'adresse, titre, description)] des pages de réglages permises."""
    cartes = [(f"reglages_{cle}", titre, DESCRIPTIONS[cle]) for cle, (titre, droit, _f) in RUBRIQUES.items() if utilisateur.has_perm(droit)]
    if utilisateur.is_superuser:
        cartes.insert(0, ("assistant", _("Relancer l'assistant de configuration"), _("Régler l'application en répondant à des questions sur vos habitudes.")))
        cartes.insert(0, ("reglages_verifications", _("Vue d'ensemble"), _("Avertissements de sécurité, versions et essai des envois.")))
        cartes.append(("reglages_serveur_email", _("Serveur d'e-mails"), _("Hôte, expéditeur, essai de connexion et d'envoi.")))
        cartes.append(("reglages_sauvegardes", _("Sauvegardes"), _("Emplacements, fréquence, phrase secrète et restauration.")))
        cartes.append(("reglages_experimental", _("Assistants connectés (MCP)"), _("Connecteur pour assistants (MCP).")))
    return cartes


def _formulaire(rubrique, utilisateur, *args):
    form = RUBRIQUES[rubrique][2](*args, instance=Instance.objects.get())
    _sans_html(form, utilisateur)
    return form


def _libelles(form):
    """(champ, libellé) : les libellés répétés d'un e-mail ou d'un lien sont précisés."""
    for nom, champ in form.fields.items():
        genre, _sep, cle = nom.partition("_")
        if genre in ("sujet", "texte", "envoi", "confirmation") and cle in MODELES:
            yield nom, f"{MODELES[cle][0]} : {champ.label}"
        elif genre == "etat":
            yield nom, f"{_('Couleur selon la demande')} : {champ.label}"
        elif genre == "lien":
            rang, _sep, partie = cle.partition("_")
            yield nom, f"{_('Lien du pied de page')} {int(rang) + 1} : {champ.label}"
        else:
            yield nom, str(champ.label)


GROUPES_REGLAGES = (
    (gettext_lazy("Application"), ("identite", "general")),
    (gettext_lazy("Modules"), ("planning", "repertoire", "orgues")),
    (gettext_lazy("Personnes et données"), ("personnes", "donnees", "securite")),
    (gettext_lazy("Envois"), ("emails", "serveur_email")),
    (gettext_lazy("Maintenance"), ("sauvegardes", "journal", "versions", "experimental")),
)


def mots_cles(nom):
    """Mots cachés d'une carte ou d'un champ ; les champs répétés (`sujet_x`, `duree_x`, `lien_0_url`) partagent ceux de leur préfixe."""
    return str(MOTS_CLES.get(nom) or MOTS_CLES.get(nom.partition("_")[0], ""))


def chercher_reglages(utilisateur, q):
    """[(libellé, page, adresse)] : les pages et les champs permis dont le libellé ou les mots cachés contiennent chaque mot de la recherche."""
    mots = sans(q).split()
    if not mots:
        return []
    trouves = []
    for nom, titre, description in cartes_reglages(utilisateur):
        url, cle = reverse(nom), nom.removeprefix("reglages_")
        if all(m in sans(f"{titre} {description} {mots_cles(nom)}") for m in mots):
            trouves.append((titre, "", url))
        if cle in RUBRIQUES:
            champs = _libelles(_formulaire(cle, utilisateur))
        elif cle == "serveur_email":
            champs = _libelles(ServeurEmailForm(reglage=ReglageEmail.objects.first() or ReglageEmail()))
        else:
            continue
        trouves += [(libelle, titre, f"{url}#id_{champ}") for champ, libelle in champs if all(m in sans(f"{libelle} {titre} {mots_cles(champ)}") for m in mots)]
    return trouves


def _rappel_donnees(utilisateur, instance):
    # Rappel au nouvel administrateur, tant qu'il n'a rien activé ni réglé.
    return utilisateur.has_perm("socle.modifier_instance") and not instance.apercu_valide_le and not instance.durees_donnees


def reglages(request, rubrique=None):
    """Un droit par rubrique ; sans rubrique demandée, l'accueil des réglages."""
    permises = {cle: titre for cle, (titre, droit, _f) in RUBRIQUES.items() if request.user.has_perm(droit)}
    if not rubrique:
        if not permises and not request.user.is_superuser:
            raise PermissionDenied
        q = request.GET.get("q", "").strip()[:100]
        cartes = cartes_reglages(request.user)
        par_nom = {c[0]: c for c in cartes}
        groupes = [(titre, [par_nom[f"reglages_{c}"] for c in cles if f"reglages_{c}" in par_nom]) for titre, cles in GROUPES_REGLAGES]
        return render(request, "socle/reglages_accueil.html", {
            "cartes": cartes, "q": q, "trouves": chercher_reglages(request.user, q),
            "vue": par_nom.get("reglages_verifications"), "assistant": par_nom.get("assistant"), "groupes": [g for g in groupes if g[1]],
            "rappel_donnees": _rappel_donnees(request.user, Instance.objects.get()),
        })
    if rubrique not in permises:
        raise PermissionDenied
    form = RUBRIQUES[rubrique][2](request.POST or None, request.FILES or None, instance=Instance.objects.get())
    for nom in ("double_auth", "fuseau", "langue", "verifier_version", "canal_versions"):  # désactivé : la valeur postée est ignorée
        if nom in form.fields and not request.user.is_superuser:
            form.fields[nom].disabled = True
            form.fields[nom].help_text = _("Seul un administrateur peut changer ce réglage.")
    if "copie_debug" in form.fields and not request.user.has_perm("socle.regler_copie_debug"):  # sans ce droit, la valeur postée est ignorée
        form.fields["copie_debug"].disabled = True
        form.fields["copie_debug"].help_text = _("Réservé à qui a le droit « Régler la copie de débogage des e-mails ».")
    _sans_html(form, request.user)
    if form.is_valid():
        if "copie_debug" in form.changed_data:
            journaliser(request.user, gettext_lazy("Copie de débogage modifiée"), Instance.objects.get(), form.cleaned_data["copie_debug"] or gettext_lazy("désactivée"), niveau=Journal.Niveau.WARNING)
        if "html" in form.changed_data:
            journaliser(request.user, gettext_lazy("HTML libre des e-mails modifié"), Instance.objects.get(), niveau=Journal.Niveau.WARNING)
        form.save()
        messages.success(request, _("Réglages enregistrés."))
        if "canal_versions" in form.changed_data and (canal := form.cleaned_data["canal_versions"]):
            for texte in versions.avis(canal):
                messages.warning(request, texte)
        return redirect(f"reglages_{rubrique}")
    extra = {"apercu": donnees.apercu(form.instance), "a_valider": donnees.a_valider(form.instance)} if rubrique == "donnees" else {}
    contexte = {"form": form, "titre": permises[rubrique], "retour": reverse("reglages"), "rappel_donnees": _rappel_donnees(request.user, form.instance)}
    return render(request, f"socle/reglages_{rubrique}.html", contexte | extra)


@require_POST
@droit("socle.modifier_instance")
def donnees_valider(request):
    """Autorise l'effacement automatique, à partir de maintenant et pour les durées en vigueur."""
    donnees.valider(Instance.objects.get())
    journaliser(request.user, gettext_lazy("Effacements automatiques activés"), "", niveau=Journal.Niveau.WARNING)
    messages.success(request, _("Effacement automatique activé."))
    return redirect("reglages_donnees")


def _sans_html(form, utilisateur):
    """Sans le droit, le HTML libre n'est ni affiché ni modifiable : la valeur postée est ignorée."""
    if not utilisateur.has_perm("socle.regler_html_email"):
        form.fields.pop("html", None)
    return form


def _saisie(request):
    """(formulaire, instance en mémoire) de la saisie en cours des e-mails ; rien n'est enregistré."""
    reelle = Instance.objects.get()
    form = _sans_html(EmailsForm(request.POST, instance=reelle), request.user)
    copie = Instance(service=reelle.service, nom=reelle.nom, copie_debug=reelle.copie_debug, couleur=reelle.couleur, orgue_contact=reelle.orgue_contact, logo=reelle.logo)
    if form.is_valid():
        copie.emails, copie.mise_en_page = form.modifies, form.mise_en_page
    return form, copie


def _erreurs(form):
    return format_html_join("", "<li>{}</li>", ((e,) for champ in form.errors.values() for e in champ))


@require_POST
@droit("socle.modifier_instance")
def email_apercu(request, cle):
    """Rendu de la saisie en cours, fait pour s'afficher dans un iframe `sandbox` : l'en-tête garde la page inoffensive même ouverte seule."""
    if cle not in MODELES and cle != "code":
        raise Http404
    form, copie = _saisie(request)
    if form.errors:
        corps = format_html("<p>{}</p><ul>{}</ul>", _("Aperçu impossible : la saisie contient des erreurs."), _erreurs(form))
        reponse = HttpResponse(format_html('<!doctype html><meta charset="utf-8"><body style="font:16px sans-serif;padding:1rem">{}', corps), status=400)
    else:
        reponse = HttpResponse(apercu(cle, copie))
    reponse["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
    reponse["X-Frame-Options"] = "SAMEORIGIN"
    reponse["Cache-Control"] = "no-store"
    return reponse


ESSAIS_EMAIL_MAX, ESSAIS_EMAIL_DUREE = 5, 10 * 60


@require_POST
@droit("socle.modifier_instance")
def email_essai(request, cle):
    """Envoie la saisie en cours, avec des données d'exemple, au compte connecté et à lui seul."""
    if cle not in MODELES:
        raise Http404
    def avis(genre, texte):
        return HttpResponse(format_html('<p class="message {}">{}</p>', genre, texte))
    if not mail_configure():
        return avis("error", _("Cette instance n'envoie pas d'e-mails."))
    form, copie = _saisie(request)
    if form.errors:
        return avis("error", format_html("{}<ul>{}</ul>", _("Essai impossible : la saisie contient des erreurs."), _erreurs(form)))
    cache_cle = f"essai_email:{request.user.pk}"
    cache.add(cache_cle, 0, ESSAIS_EMAIL_DUREE)
    if cache.incr(cache_cle) > ESSAIS_EMAIL_MAX:
        return avis("error", _("Trop d'essais envoyés. Réessayez dans quelques minutes."))
    copie.orgue_contact = copie.orgue_contact or "contact@exemple.org"
    sujet, brut, blocs = composer(cle, copie, exemple())
    try:
        envoyer_message(cle, request.user.email, f"[Essai] {sujet}", brut, blocs, instance=copie)
    except OSError:
        return avis("error", _("L'envoi a échoué. Réessayez."))
    journaliser(request.user, gettext_lazy("E-mail d'essai envoyé"), MODELES[cle][0])
    return avis("success", _("Essai envoyé à votre adresse."))


@require_POST
@droit("socle.modifier_instance")
def email_retablir(request):
    reelle = Instance.objects.get()  # le HTML libre ne s'efface que par qui en a le droit
    garde = {"html": reelle.mise_en_page["html"]} if "html" in reelle.mise_en_page and not request.user.has_perm("socle.regler_html_email") else {}
    Instance.objects.update(mise_en_page=garde)
    journaliser(request.user, gettext_lazy("Mise en page des e-mails rétablie"), "", niveau=Journal.Niveau.WARNING)
    messages.success(request, _("Mise en page d'origine rétablie."))
    return redirect("reglages_emails")


@droit("socle.modifier_instance")
def mediatheque(request):
    form = ImageForm(request.POST or None, request.FILES or None)
    if form.is_valid():
        journaliser(request.user, gettext_lazy("Image ajoutée à la médiathèque"), form.save())
        messages.success(request, _("Image ajoutée."))
        return redirect("mediatheque")
    return render(request, "socle/mediatheque.html", {"form": form, "images": ImageMediatheque.objects.all()})


@droit("socle.modifier_instance")
def mediatheque_supprimer(request, pk):
    return supprimer(request, get_object_or_404(ImageMediatheque, pk=pk), "mediatheque")


@droit("socle.modifier_instance")
def mediatheque_image(request, pk):
    objet = get_object_or_404(ImageMediatheque, pk=pk)
    try:
        contenu = objet.fichier.open()
    except FileNotFoundError:
        raise Http404
    return FileResponse(contenu, content_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


@require_POST
@droit("socle.regler_identite")
def logo_retirer(request):
    instance = Instance.objects.get()
    ancien, instance.logo = instance.logo.name, ""
    instance.save(update_fields=["logo"])
    effacer_logo(instance, ancien)
    messages.success(request, _("Logo retiré."))
    return redirect("reglages_identite")


@require_POST
@droit("socle.regler_identite")
def icone_retirer(request):
    instance = Instance.objects.get()
    ancien, instance.favicon = instance.favicon.name, ""
    instance.save(update_fields=["favicon"])
    effacer_logo(instance, ancien)
    messages.success(request, _("Icône d'onglet par défaut rétablie."))
    return redirect("reglages_identite")


@login_not_required  # affiché dès la page de connexion
def logo(request):
    return _image_publique(Instance.objects.get().logo)


@login_not_required
def icone(request):
    return _image_publique(Instance.objects.get().favicon)


def _image_publique(fichier):
    if not fichier or not fichier.storage.exists(fichier.name):
        raise Http404
    reponse = FileResponse(fichier.open())
    # L'adresse contient le nom du fichier, qui change avec chaque image.
    reponse["Cache-Control"] = "public, max-age=31536000, immutable"
    return reponse


@droit("socle.gerer_lieux")
def lieux(request):
    return render(request, "socle/lieux.html", {"lieux": Lieu.objects.all().prefetch_related("occupe_aussi")})


@droit("socle.gerer_lieux")
def lieu_editer(request, pk=None):
    lieu = get_object_or_404(Lieu, pk=pk) if pk else None
    form = LieuForm(request.POST or None, instance=lieu)
    if form.is_valid():
        form.save()
        return redirect("lieux")
    return formulaire(request, form, _("Lieu"), "lieux")


@droit("socle.gerer_lieux")
def lieu_supprimer(request, pk):
    return supprimer(request, get_object_or_404(Lieu, pk=pk), "lieux")


def depart_personne(request, personne, journal, retour, **contexte):
    """Confirmation (GET) puis anonymisation (POST avec case cochée). Le droit est vérifié par l'appelant."""
    if request.method == "POST" and request.POST.get("confirme") == "1":
        with transaction.atomic():
            if isinstance(personne, Utilisateur) and dernier_administrateur(personne):
                messages.error(request, _("Il faut au moins un administrateur actif : nommez-en un autre d'abord."))
                return redirect(retour)
            depart.anonymiser(personne)
        journaliser(request.user, gettext_lazy("Départ d'une personne"), journal, niveau=Journal.Niveau.WARNING)
        messages.success(request, _("Données effacées. L'historique reste, sous le nom « Ancien membre »."))
        return redirect(retour)
    return render(request, "socle/depart.html", {"personne": personne, "retour": resolve_url(retour), "erreur": request.method == "POST"} | contexte)


@droit("socle.effacer_donnees_personne")
def depart_compte(request, pk):
    cible = compte_gerable(request, pk)
    if cible == request.user:
        raise PermissionDenied(_("Vous ne pouvez pas effacer votre propre compte."))
    return depart_personne(request, cible, _("Compte n° %d") % pk, "utilisateurs")


@droit("socle.effacer_donnees_personne")
def depart_exterieur(request, pk):
    """Bloqué tant qu'il a des affectations ou des réservations à venir : « Libérer » les retire d'abord."""
    personne = get_object_or_404(apps.get_model("planning", "Exterieur"), pk=pk)
    postes = personne.poste_set.filter(office__annule=False, office__fin__gt=now())
    reservations = personne.reservation_set.filter(refusee=False, fin__gt=now())
    liberer = request.method == "POST" and "liberer" in request.POST
    if liberer and request.POST.get("confirme") == "1":
        from planning.views import verrou  # module chargé à la demande

        verrou()  # les affectations d'abord, puis les orgues, comme partout
        # Même verrou que `orgues.occupation.verrouiller` : une réponse ou une modification en cours recréerait le créneau.
        list(apps.get_model("orgues", "Orgue").objects.select_for_update().filter(pk__in=reservations.values("orgue")).order_by("pk"))
        for poste in postes:
            poste.affecter(None)
        for reservation in reservations:
            reservation.delete()
        messages.success(request, _("Affectations et réservations à venir libérées : la suppression est maintenant possible."))
        return redirect(request.path)
    if postes or reservations:
        return render(request, "socle/liberer.html", {"personne": personne, "retour": reverse("exterieurs"), "postes": len(postes), "reservations": len(reservations), "erreur": liberer})
    return depart_personne(request, personne, _("Extérieur n° %d") % pk, "exterieurs", exterieur=True)
