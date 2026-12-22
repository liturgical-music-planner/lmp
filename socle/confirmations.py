"""Actions qui demandent une confirmation ; l'administrateur peut l'enlever une par une dans « Réglages »."""

from django.utils.translation import gettext_lazy as _

ACTIONS = {
    "modifier_passe": _("Modifier ou supprimer quelque chose de passé (l'action est enregistrée au journal)"),
    "valider_absence": _("Valider une absence qui retire la personne d'offices"),
    "supprimer_office": _("Supprimer un office"),
    "supprimer": _("Supprimer un autre élément (type, fonction, lieu, extérieur, absence…)"),
    "annuler_office": _("Annuler un office (la confirmation permet d'indiquer un motif)"),
    "retirer_logo": _("Retirer le logo"),
    "retirer_icone": _("Retirer l'icône d'onglet"),
    "retablir_mise_en_page": _("Rétablir la mise en page des e-mails"),
    "desactiver_compte": _("Désactiver un compte"),
    "vider_notifications": _("Supprimer toutes ses notifications"),
    "retirer_double_auth": _("Retirer la double authentification d'un compte"),
    "lien": _("Remplacer ou révoquer un lien d'accès"),
}


def a_confirmer(instance, action):
    if action not in ACTIONS:
        raise KeyError(action)
    return action not in instance.sans_confirmation
