from django.apps import AppConfig
from django.db.models.signals import post_migrate
from django.utils.translation import gettext_lazy as _

from .langues import NP

TECHNIQUE = NP("modèle de droits", "Administrateur technique")
MAITRE = NP("modèle de droits", "Maître de chapelle")
MODELES = [TECHNIQUE, MAITRE, NP("modèle de droits", "Organiste"), NP("modèle de droits", "Gestion des orgues"), NP("modèle de droits", "Chantre")]


REGLAGES = ["modifier_instance", "regler_identite", "regler_planning", "regler_repertoire", "regler_orgues"]
# Droits nés après le premier, par migration : qui avait « modifier_instance » les reçoit.
NOUVEAUX = {"0007_reglages": REGLAGES[1:3], "0010_repertoire": REGLAGES[3:4], "0014_orgues": REGLAGES[4:]}


def installer(using, plan=(), **kwargs):
    """Crée l'instance et les modèles de droits de départ, une seule fois."""
    from django.contrib.auth.models import Group

    from .droits import catalogue
    from .fuseau import du_env
    from .models import Instance

    if Instance.objects.using(using).exists():
        faites = {m.name for m, retour in plan if m.app_label == "socle" and not retour}
        for migration in faites & NOUVEAUX.keys():
            separer_reglages(using, NOUVEAUX[migration])
        return
    technique = [
        "voir_utilisateurs",
        "creer_utilisateur",
        "modifier_utilisateur",
        "desactiver_utilisateur",
        "generer_lien",
        "voir_journal",
        "voir_annuaire",
        *REGLAGES,
    ]
    tous = catalogue().using(using)
    modeles = {
        TECHNIQUE: tous.filter(codename__in=technique),
        MAITRE: tous.exclude(codename__in=REGLAGES),
        # Leurs droits viennent des autres modules (voir planning/apps.py).
        "Organiste": [],
        "Gestion des orgues": [],
        "Chantre": [],
    }
    for nom, permissions in modeles.items():
        Group.objects.using(using).get_or_create(name=nom)[0].permissions.set(permissions)
    Instance.objects.using(using).create(pk=1, fuseau=du_env())


def renommer_droits(app_config, using, **kwargs):
    """Django crée les droits, mais ne met pas à jour l'intitulé de ceux qui existent."""
    from django.contrib.auth.models import Permission

    for modele in app_config.get_models():
        for codename, nom in modele._meta.permissions:
            droits = Permission.objects.using(using).filter(content_type__app_label=app_config.label, codename=codename)
            droits.exclude(name=nom).update(name=nom)


def separer_reglages(using, noms):
    """Le droit unique sur les réglages est devenu un droit par rubrique : personne ne perd rien, ni ne gagne rien."""
    from .droits import catalogue, donner_au_modele

    ancien = catalogue().using(using).get(codename="modifier_instance")
    nouveaux = catalogue().using(using).filter(codename__in=noms)
    for groupe in ancien.group_set.all():
        donner_au_modele(groupe, nouveaux)
    for compte in ancien.user_set.all():
        compte.user_permissions.add(*nouveaux)


class SocleConfig(AppConfig):
    name = "socle"
    titre = _("Application")  # dans le journal
    # Pour l'écran des droits : chaque modèle qui porte des permissions doit figurer dans une catégorie.
    CATEGORIES = [(_("Utilisateurs et droits"), ["utilisateur", "journal"]), (_("Réglages et lieux"), ["instance", "lieu"])]

    def ready(self):
        # Après la création des permissions, que Django fait lui aussi sur ce signal.
        post_migrate.connect(renommer_droits)
        post_migrate.connect(installer, sender=self)
        from django.db.models.signals import m2m_changed

        from .droits import modeles_attribues
        from .models import Utilisateur

        m2m_changed.connect(modeles_attribues, sender=Utilisateur.groups.through, dispatch_uid="modeles_attribues")
        from .journal import brancher

        brancher()
