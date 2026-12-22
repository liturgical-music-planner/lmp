from django.apps import AppConfig
from django.db.models.signals import post_migrate
from django.utils.translation import gettext_lazy as _

from socle.apps import MAITRE

# Droits ajoutés aux modèles de départ par chaque migration qui en crée, la première fois qu'elle passe.
DROITS = {
    "0001_initial": {
        MAITRE: ["voir_partitions", "gerer_repertoire"],
        "Organiste": ["voir_partitions"],
        "Chantre": ["voir_partitions"],
    },
    "0002_partitions": {MAITRE: ["publier_partitions"]},
    "0004_programmes": {MAITRE: ["composer_programmes"]},
}

# Listes de départ, modifiables ensuite.
MOMENTS = [
    "Entrée", "Aspersion", "Hymne", "Kyrie", "Gloria", "Psaume", "Acclamation de l'Évangile", "Magnificat", "Credo",
    "Prière universelle", "Offertoire", "Sanctus", "Anamnèse", "Notre Père", "Agnus Dei", "Communion", "Action de grâce",
    "Adoration", "Procession", "Envoi",
]  # fmt: skip

MESSE = [
    "Entrée", "Kyrie", "Gloria", "Psaume", "Acclamation de l'Évangile", "Prière universelle", "Offertoire", "Sanctus",
    "Anamnèse", "Agnus Dei", "Communion", "Action de grâce", "Envoi",
]  # fmt: skip
PROGRAMMES = {"Messe": MESSE, "Messe internationale": MESSE, "Vêpres": ["Hymne", "Psaume", "Magnificat", "Prière universelle", "Envoi"]}


def installer(using, plan=(), **kwargs):
    from django.contrib.auth.models import Group, Permission

    from socle.droits import donner_au_modele

    from planning.models import TypeOffice

    from .models import LigneType, Moment, ProgrammeType, Temps

    faites = {m.name for m, retour in plan if m.app_label == "repertoire" and not retour}
    for migration in faites & DROITS.keys():
        for nom, codes in DROITS[migration].items():
            if groupe := Group.objects.using(using).filter(name=nom).first():
                droits = Permission.objects.using(using).filter(content_type__app_label="repertoire", codename__in=codes)
                donner_au_modele(groupe, droits)
    if "0001_initial" in faites:
        for n, nom in enumerate(MOMENTS, 1):
            Moment.objects.using(using).create(nom=nom, ordre=n * 10)
        psaume = Moment.objects.using(using).get(nom="Psaume")
        Moment.objects.using(using).filter(nom="Acclamation de l'Évangile").update(partage=psaume)
        for n, (saison, nom) in enumerate(Temps.Saison.choices, 1):
            Temps.objects.using(using).create(nom=nom, saison=saison, ordre=n * 10)
    if "0004_programmes" in faites:
        for type_office in TypeOffice.objects.using(using).filter(nom__in=PROGRAMMES):
            modele = ProgrammeType.objects.using(using).create(type=type_office)
            for nom in PROGRAMMES[type_office.nom]:
                LigneType.objects.using(using).create(programme=modele, moment=Moment.objects.using(using).get(nom=nom))
    if "0005_lectures" in faites:
        ProgrammeType.objects.using(using).filter(type__nom__startswith="Messe").update(lectures=True)


class RepertoireConfig(AppConfig):
    name = "repertoire"
    titre = _("Répertoire")  # dans le journal
    CATEGORIES = [(_("Répertoire"), ["chant", "partition"]), (_("Programmes des offices"), ["programme"])]

    def ready(self):
        from planning.complements import OFFICE

        from .programme import section

        OFFICE.append(section)
        # Après la création des permissions et celle des modèles de droits (socle), sur ce même signal.
        post_migrate.connect(installer, sender=self)
