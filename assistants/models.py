from django.db import models
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

from socle.models import Utilisateur


class Jeton(models.Model):
    """Jeton personnel d'un compte pour un assistant. Montré une seule fois : seule son empreinte est gardée (voir `acces`)."""

    journal_important = True
    journal_secrets = {"empreinte"}

    compte = models.ForeignKey(Utilisateur, models.CASCADE)
    nom = models.CharField(_("nom"), max_length=60, help_text=_("Pour le reconnaître : l'assistant ou l'ordinateur qui s'en sert."))
    empreinte = models.CharField(max_length=64, unique=True, editable=False)
    ecriture = models.BooleanField(
        _("autoriser aussi l'écriture"), default=False,
        help_text=_("L'assistant pourra créer, modifier et supprimer avec vos droits, si l'administrateur a autorisé l'écriture."),
    )
    cree_le = models.DateTimeField(auto_now_add=True)
    expire_le = models.DateTimeField()
    utilise_le = models.DateTimeField(null=True, editable=False)

    class Meta:
        verbose_name = _("jeton d'assistant")
        ordering = ["-cree_le", "-pk"]
        default_permissions = ()

    def __str__(self):
        return self.nom

    @property
    def expire(self):
        return self.expire_le <= now()
