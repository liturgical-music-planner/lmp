from django.apps import AppConfig
from django.db.models.signals import post_migrate
from django.utils.translation import gettext_lazy as _

from socle.apps import MAITRE
from socle.langues import NP, modele_de_depart

# Droits ajoutés aux modèles de départ par chaque migration qui en crée, la première fois qu'elle passe.
TOUS = None
DROITS = {
    "0001_initial": {MAITRE: TOUS, "Organiste": ["voir_planning"], "Chantre": ["voir_planning"]},
    "0002_affectations": {
        MAITRE: ["affecter", "se_proposer", "gerer_competences", "gerer_exterieurs"],
        "Organiste": ["se_proposer"],
        "Chantre": ["se_proposer"],
    },
    "0003_absences": {MAITRE: ["voir_absences", "valider_absences"]},
    "0004_calendrier": {MAITRE: ["gerer_calendrier"]},
}

# Départ minimal : le reste se crée dans les réglages.
FONCTIONS = [NP("fonction", "Animateur"), NP("fonction", "Organiste")]
ORDRE = {"Animateur": 0, "Organiste": 1}
TYPES = {NP("type d'office", "Messe"): (60, [1, 1])}  # durée en minutes, puis besoins dans l'ordre de FONCTIONS
PLURIELS = {"Messe": NP("type d'office", "Messes")}
OFFICES_AELF = {"Messe": "messes"}


def installer(using, plan=(), **kwargs):
    from django.contrib.auth.models import Permission

    from socle.droits import donner_au_modele

    from .models import BesoinType, Fonction, TypeOffice

    faites = {m.name for m, retour in plan if m.app_label == "planning" and not retour}
    for migration in faites & DROITS.keys():
        for nom, codes in DROITS[migration].items():
            groupe = modele_de_depart(using, nom)
            if groupe:
                droits = Permission.objects.using(using).filter(content_type__app_label="planning")
                donner_au_modele(groupe, droits if codes is TOUS else droits.filter(codename__in=codes))
    if "0001_initial" in faites:
        fonctions = [
            Fonction.objects.using(using).create(nom=nom, ordre=ORDRE[nom]) for nom in FONCTIONS
        ]
        for nom, (duree, besoins) in TYPES.items():
            type_office = TypeOffice.objects.using(using).create(
                nom=nom, duree=duree, pluriel=PLURIELS.get(nom, ""), office_aelf=OFFICES_AELF.get(nom, "")
            )
            for fonction, nombre in zip(fonctions, besoins):
                if nombre:
                    BesoinType.objects.using(using).create(type=type_office, fonction=fonction, nombre=nombre)
        # Les modèles de départ portent la fonction du même nom.
        for nom in ("Organiste",):
            groupe = modele_de_depart(using, nom)
            if groupe:
                groupe.fonctions.add(*(f for f in fonctions if f.nom == nom))
    if "0002_affectations" in faites:
        for principal in Fonction.objects.using(using).filter(nom=FONCTIONS[0]):
            principal.inclut.add(*Fonction.objects.using(using).filter(nom="Chantre"))


def groupes_modifies(sender, instance, action, reverse, pk_set, **kwargs):
    """Attribuer ou retirer un modèle de droits à un compte met ses fonctions à jour."""
    from socle.models import Utilisateur

    from .models import synchroniser

    if action not in ("post_add", "post_remove", "post_clear"):
        return
    if reverse:  # depuis le modèle : `instance` est le groupe ; `post_clear` n'en dit pas plus (voir `modele_editer`)
        comptes = Utilisateur.objects.filter(pk__in=pk_set or [])
    else:
        comptes = [instance]
    for compte in comptes:
        synchroniser(compte)


class PlanningConfig(AppConfig):
    name = "planning"
    titre = _("Planning")  # dans le journal
    CATEGORIES = [
        (_("Offices et planning"), ["office"]),
        (_("Affectations"), ["poste"]),
        (_("Absences"), ["absence"]),
        (_("Types d'office et fonctions"), ["typeoffice", "fonction"]),
        (_("Extérieurs"), ["exterieur"]),
        (_("Mineurs"), ["autorisation"]),
        (_("Calendrier liturgique"), ["celebration"]),
    ]

    def ready(self):
        # Après la création des permissions et celle des modèles de droits (socle), sur ce même signal.
        post_migrate.connect(installer, sender=self)
        from django.db.models.signals import m2m_changed

        from socle.models import Utilisateur

        from . import complements, lieux

        complements.CHANGEMENTS.append(lieux.avertir)
        m2m_changed.connect(groupes_modifies, sender=Utilisateur.groups.through, dispatch_uid="fonctions_des_modeles")
