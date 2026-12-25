from django.db.models import Max
from django.utils.functional import SimpleLazyObject
from django.utils.translation import gettext_lazy as _

from .forms import RUBRIQUES
from .models import Instance, ReglageSauvegarde
from .sauvegarde import alerte

REGLAGES = [droit for _titre, droit, _form in RUBRIQUES.values()]

# Par groupe : titre, puis ses entrées. Entrée : page (c'est aussi le nom de l'icône), libellé, droit (ou liste : un seul suffit), débuts des noms de pages de la rubrique.
MENU = [
    ("", [
        ("accueil", _("Accueil"), None, ("accueil",)),
        ("planning", _("Planning"), "planning.voir_planning", ("planning", "office", "publier")),
        ("attribution", _("Attribution des rôles"), "planning.affecter", ("attribution",)),
        ("absences", _("Absences"), None, ("absence",)),
        ("chants", _("Répertoire"), "repertoire.voir_partitions", ("chant", "partition", "recueil", "reference", "depots", "demandes")),
        ("maker", _("Préparer les programmes"), "repertoire.composer_programmes", ("maker",)),
        ("orgues", _("Orgues"), "orgues.voir_orgues", ("orgue", "reservation", "entretien", "signalement")),
        ("notifications", _("Notifications"), None, ("notifications",)),
    ]),
    (_("Organisation"), [
        ("utilisateurs", _("Utilisateurs"), "socle.voir_utilisateurs", ("utilisateur", "competences", "ecrire", "exterieur")),
        ("fonctions", _("Fonctions"), "planning.gerer_types", ("fonction",)),
        ("annuaire", _("Annuaire"), "socle.voir_annuaire", ("annuaire",)),
        ("exterieurs", _("Extérieurs"), "planning.gerer_exterieurs", ("exterieur",)),  # sinon, un onglet d'« Utilisateurs »
        ("types", _("Structure des offices"), "planning.gerer_types", ("type", "groupe", "classement", "moment", "temps")),
        ("classement", _("Structure des offices"), "repertoire.gerer_repertoire", ("type", "classement", "moment", "temps")),  # sinon, un onglet de « types »
        ("lieux", _("Lieux"), "socle.gerer_lieux", ("lieu",)),
        ("calendrier", _("Calendrier liturgique"), "planning.gerer_calendrier", ("calendrier", "celebration")),
    ]),
    (_("Administration"), [
        ("modeles", _("Modèles de droits"), "socle.gerer_modeles", ("modele",)),
        ("reglages", _("Réglages"), REGLAGES, ("reglages",)),
        ("journal", _("Journal"), "socle.voir_journal", ("journal",)),
    ]),
]


def menu(request):
    from planning.models import prepare_programmes

    page = (request.resolver_match and request.resolver_match.url_name) or ""
    deja = {"exterieurs"} if request.user.has_perm("socle.voir_utilisateurs") else set()
    if request.user.has_perm("planning.gerer_types"):
        deja.add("classement")
    groupes = [
        (titre_groupe, [
            {"nom": nom, "titre": titre, "ici": page.startswith(debuts)}
            for nom, titre, droit, debuts in groupe
            if not droit or any(request.user.has_perm(d) for d in ([droit] if isinstance(droit, str) else droit)) or nom == "maker" and prepare_programmes(request.user)
            if nom not in deja
        ])
        for titre_groupe, groupe in MENU
    ]
    return [(titre_groupe, groupe) for titre_groupe, groupe in groupes if groupe]


def alerte_sauvegarde(request):
    page = (request.resolver_match and request.resolver_match.url_name) or ""
    if not request.user.is_superuser or page.startswith(("reglages_sauvegardes", "reglages_verifications")):
        return None
    return alerte(ReglageSauvegarde.objects.first())


def rappel_calendrier(request):
    from planning.calendrier_aelf import rappel

    page = (request.resolver_match and request.resolver_match.url_name) or ""
    if page == "calendrier_importer" or not request.user.has_perm("planning.gerer_calendrier"):
        return ""
    return rappel()


def instance(request):
    return {
        "alerte_sauvegarde": SimpleLazyObject(lambda: alerte_sauvegarde(request)),
        "rappel_calendrier": SimpleLazyObject(lambda: rappel_calendrier(request)),
        "instance": SimpleLazyObject(Instance.objects.first),
        # Lus par les gabarits seulement quand la personne est connectée.
        "menu": SimpleLazyObject(lambda: menu(request)),
        # Barre du bas sur téléphone : trois entrées, sans l'attribution des rôles.
        "menu_bas": SimpleLazyObject(lambda: [e for e in menu(request)[0][1] if e["nom"] != "attribution"][:3]),
        "derniere_notification": SimpleLazyObject(lambda: request.user.notification_set.aggregate(m=Max("pk"))["m"] or 0),
        "non_lues": SimpleLazyObject(lambda: request.user.notification_set.filter(lue=False).count()),
    }
