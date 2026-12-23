"""Journal automatique : toute création, modification ou suppression d'un élément des modules.

Un modèle peut préciser :
- `journal_sans = True` : jamais inscrit (détail d'un autre élément, ou déjà inscrit autrement) ;
- `journal_detail = True` : sa suppression courante n'est qu'un détail ;
- `journal_important = True` : ses modifications sont au niveau « info » ;
- `journal_ignores` : champs internes, sans intérêt ;
- `journal_secrets` : champs dont on dit qu'ils ont changé, sans en montrer la valeur ;
- `est_passe` : toucher à ce qui est passé est toujours inscrit, avec l'ancienne valeur.
Les modifications en masse (`update`, `bulk_create`) échappent à Django : les inscrire à la main avec `journaliser`.
"""

import sys
from contextvars import ContextVar
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.core.signals import got_request_exception
from django.db import DatabaseError, models
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.utils.timezone import now
from django.utils.translation import gettext as _

from .langues import langue_commune
from .masque import masquer
from .models import Journal

demandeur = ContextVar("demandeur", default=None)


class ActeurMiddleware:
    """Retient qui fait la demande ; par le lien d'un extérieur, personne n'est connecté."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        jeton = demandeur.set(request.user)
        try:
            return self.get_response(request)
        finally:
            demandeur.reset(jeton)


def suivi(modele):
    return modele._meta.app_label in settings.MODULES and not getattr(modele, "journal_sans", False)


def inscrire(objet, action, detail="", niveau=Journal.Niveau.DEBUG):
    from .droits import journaliser

    personne = demandeur.get()
    if personne is None:  # installation, migration, ligne de commande
        return
    acteur = personne if personne.is_authenticated else _("Sans compte")
    cible = objet.resume() if hasattr(objet, "resume") else objet
    journaliser(acteur, f"{action} : {objet._meta.verbose_name}", cible, detail, niveau, module=objet._meta.app_label)


def en_commun(fonction):
    """Rien à inscrire hors d'une page ; sinon, dans la langue de l'instance."""

    @wraps(fonction)
    def inscription(*args, **kwargs):
        if demandeur.get() is not None:
            with langue_commune():
                fonction(*args, **kwargs)

    return inscription


def montrer(champ, valeur):
    if isinstance(champ, models.BooleanField):
        return _("oui") if valeur else _("non")
    if valeur in (None, ""):
        return "–"
    if isinstance(champ, models.ForeignKey):
        return str(champ.related_model._base_manager.filter(pk=valeur).first() or "–")
    if isinstance(champ, models.DateTimeField):
        from django.utils.formats import date_format
        from django.utils.timezone import localtime

        return date_format(localtime(valeur), "d/m/Y H:i")
    texte = " ".join(str(dict(champ.flatchoices).get(valeur, valeur) if champ.choices else valeur).split())
    return texte if len(texte) <= 80 else texte[:79] + "…"


def differences(avant, apres, seulement=None):
    secrets = getattr(apres, "journal_secrets", ())
    lignes = []
    for champ in apres._meta.concrete_fields:
        ancien, nouveau = getattr(avant, champ.attname), getattr(apres, champ.attname)
        if seulement is not None and champ.name not in seulement:
            continue
        if ancien == nouveau or champ.name in getattr(apres, "journal_ignores", ()):
            continue
        valeurs = "" if champ.name in secrets else f" : {montrer(champ, ancien)} → {montrer(champ, nouveau)}"
        lignes.append(f"{champ.verbose_name}{valeurs}")
    return " ; ".join(lignes)


def avant_enregistrement(sender, instance, raw=False, **kwargs):
    if not raw and suivi(sender):
        instance._avant = sender._base_manager.filter(pk=instance.pk).first() if instance.pk else None


@en_commun
def apres_enregistrement(sender, instance, raw=False, created=False, update_fields=None, **kwargs):
    if raw or not suivi(sender):
        return
    avant, niveaux = instance.__dict__.pop("_avant", None), Journal.Niveau
    passe = getattr(instance, "est_passe", False) or getattr(avant, "est_passe", False)
    important = getattr(sender, "journal_important", False)
    niveau = niveaux.WARNING if passe else niveaux.INFO if important else niveaux.DEBUG
    if created or not avant:
        inscrire(instance, _("Création"), niveau=niveau)
    elif detail := differences(avant, instance, update_fields):
        inscrire(instance, _("Correction après coup") if passe else _("Modification"), detail, niveau)


@en_commun
def apres_suppression(sender, instance, origin=None, **kwargs):
    # Ce qui disparaît avec un autre élément n'est pas répété.
    directe = origin is instance or isinstance(origin, models.QuerySet) and origin.model is sender
    if not suivi(sender) or not directe:
        return
    niveaux = Journal.Niveau
    detail = getattr(sender, "journal_detail", False) and not getattr(instance, "est_passe", False)
    inscrire(instance, _("Suppression"), niveau=niveaux.DEBUG if detail else niveaux.WARNING)


@en_commun
def apres_liaison(sender, instance, action, reverse, model, pk_set, **kwargs):
    actions = {"post_add": _("Ajout"), "post_remove": _("Retrait"), "post_clear": _("Retrait de tout")}
    if action not in actions or not suivi(type(instance)) or not suivi(model) or pk_set is not None and not pk_set:
        return
    liens = ", ".join(str(x) for x in model._base_manager.filter(pk__in=pk_set or ()))
    inscrire(instance, f"{actions[action]}, {model._meta.verbose_name_plural}", liens)


def erreur_serveur(sender, request, **kwargs):
    """Page qui a échoué. Le détail technique reste dans `docker compose logs`, jamais ici."""
    from .droits import journaliser

    personne = demandeur.get()
    acteur = personne if personne and personne.is_authenticated else _("Sans compte")
    trouvee = request.resolver_match
    page = f"/{trouvee.route}" if trouvee and "jeton" in trouvee.kwargs else masquer(request.path)  # un jeton ouvre l'accès : jamais au journal
    try:
        journaliser(acteur, _("Erreur de l'application"), page, sys.exc_info()[0].__name__, Journal.Niveau.CRITICAL)
    except DatabaseError:  # la base elle-même est en panne : il n'y a nulle part où écrire
        pass


def purger(instance):
    """Une fois par jour (`planning.rappels`) : efface ce qui a dépassé la durée de son niveau."""
    for niveau in Journal.Niveau:
        if jours := getattr(instance, f"journal_{niveau.name.lower()}"):
            Journal.objects.filter(niveau=niveau, date__lt=now() - timedelta(days=jours)).delete()


def brancher():
    got_request_exception.connect(erreur_serveur)
    pre_save.connect(avant_enregistrement)
    post_save.connect(apres_enregistrement)
    post_delete.connect(apres_suppression)
    m2m_changed.connect(apres_liaison)
