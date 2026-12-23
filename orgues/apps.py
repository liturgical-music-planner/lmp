from django.apps import AppConfig
from django.db.models.signals import post_migrate
from django.utils.translation import gettext_lazy as _

from socle.apps import MAITRE
from socle.langues import modele_de_depart

# Droits ajoutés aux modèles de départ par chaque migration qui en crée, la première fois qu'elle passe.
DROITS = {
    "0001_initial": {
        MAITRE: ["voir_orgues", "gerer_orgues", "reserver_orgue", "voir_reservants"],
        "Gestion des orgues": ["voir_orgues", "gerer_orgues", "voir_reservants"],
        "Organiste": ["voir_orgues", "reserver_orgue"],
    },
    "0002_suivi": {MAITRE: ["signaler"], "Organiste": ["signaler"]},
}


def installer(using, plan=(), **kwargs):
    from django.contrib.auth.models import Permission

    from socle.droits import donner_au_modele

    faites = {m.name for m, retour in plan if m.app_label == "orgues" and not retour}
    for migration in faites & DROITS.keys():
        for nom, codes in DROITS[migration].items():
            if groupe := modele_de_depart(using, nom):
                droits = Permission.objects.using(using).filter(content_type__app_label="orgues", codename__in=codes)
                donner_au_modele(groupe, droits)


class OrguesConfig(AppConfig):
    name = "orgues"
    titre = _("Orgues")  # dans le journal
    CATEGORIES = [(_("Orgues"), ["orgue", "reservation", "signalement"])]

    def ready(self):
        from planning.complements import ACCES, CHANGEMENTS, RAPPELS

        from .occupation import controler_offices, creneaux
        from .suivi import rappeler

        CHANGEMENTS.append(controler_offices)
        ACCES.append(creneaux)
        RAPPELS.append(rappeler)
        post_migrate.connect(installer, sender=self)
        from socle.donnees import charger

        charger()
