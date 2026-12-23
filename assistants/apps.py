from django.apps import AppConfig
from django.db.models.signals import post_save
from django.utils.translation import gettext_lazy as _


class AssistantsConfig(AppConfig):
    name = "assistants"
    titre = _("Assistants")  # dans le journal
    CATEGORIES = []  # aucun droit propre : un assistant a ceux du compte

    def ready(self):
        from planning.complements import RAPPELS
        from socle.models import Utilisateur

        from . import chants, lecture, offices, orgues, programmes, recueils  # noqa: F401  inscrit les outils
        from .acces import compte_enregistre, purger

        post_save.connect(compte_enregistre, sender=Utilisateur, dispatch_uid="assistants")
        RAPPELS.append(purger)
