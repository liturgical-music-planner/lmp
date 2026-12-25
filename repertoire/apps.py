from django.apps import AppConfig
from django.db.models.signals import post_migrate
from django.utils.translation import gettext_lazy as _

from socle.apps import MAITRE
from socle.langues import NP, modele_de_depart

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
    NP("moment de la célébration", "Entrée"),
    NP("moment de la célébration", "Aspersion"),
    NP("moment de la célébration", "Hymne"),
    NP("moment de la célébration", "Kyrie"),
    NP("moment de la célébration", "Gloria"),
    NP("moment de la célébration", "Psaume"),
    NP("moment de la célébration", "Acclamation de l'Évangile"),
    NP("moment de la célébration", "Magnificat"),
    NP("moment de la célébration", "Credo"),
    NP("moment de la célébration", "Prière universelle"),
    NP("moment de la célébration", "Offertoire"),
    NP("moment de la célébration", "Sanctus"),
    NP("moment de la célébration", "Anamnèse"),
    NP("moment de la célébration", "Notre Père"),
    NP("moment de la célébration", "Agnus Dei"),
    NP("moment de la célébration", "Communion"),
    NP("moment de la célébration", "Action de grâce"),
    NP("moment de la célébration", "Adoration"),
    NP("moment de la célébration", "Procession"),
    NP("moment de la célébration", "Envoi"),
]

MESSE = [
    "Entrée", "Kyrie", "Gloria", "Psaume", "Acclamation de l'Évangile", "Prière universelle", "Offertoire", "Sanctus",
    "Anamnèse", "Agnus Dei", "Communion", "Action de grâce", "Envoi",
]  # fmt: skip
# Règles de départ de ces moments à la messe (`planning.models.SelonLeJour`) ; un bouton du programme type les propose aussi.
REGLES_MESSE = {
    "Gloria": {"jours": "fetes", "sauf_avent": True, "sauf_careme": True},
    "Prière universelle": {"jours": "solennites"},
}
PROGRAMMES = {"Messe": MESSE, "Messe internationale": MESSE, "Vêpres": ["Hymne", "Psaume", "Magnificat", "Prière universelle", "Envoi"]}


def installer(using, plan=(), **kwargs):
    from django.contrib.auth.models import Permission

    from socle.droits import donner_au_modele

    from planning.models import TypeOffice

    from .models import Etiquette, LigneType, Moment, ProgrammeType, Temps

    faites = {m.name for m, retour in plan if m.app_label == "repertoire" and not retour}
    for migration in faites & DROITS.keys():
        for nom, codes in DROITS[migration].items():
            if groupe := modele_de_depart(using, nom):
                droits = Permission.objects.using(using).filter(content_type__app_label="repertoire", codename__in=codes)
                donner_au_modele(groupe, droits)
    if "0001_initial" in faites:
        for n, nom in enumerate(MOMENTS, 1):
            Moment.objects.using(using).create(nom=nom, ordre=n * 10)
        psaume = Moment.objects.using(using).get(nom="Psaume")
        Moment.objects.using(using).filter(nom="Acclamation de l'Évangile").update(partage=psaume)
        # Nouvelles instances seulement : une instance existante garde ses étiquettes telles quelles.
        messe = Etiquette.objects.using(using).create(nom="Messe")
        messe.moment_set.add(*Moment.objects.using(using).filter(nom__in=[*MESSE, "Aspersion", "Credo", "Notre Père"]))
        for n, (saison, nom) in enumerate(Temps.Saison.choices, 1):
            Temps.objects.using(using).create(nom=nom, saison=saison, ordre=n * 10)
    if "0004_programmes" in faites:
        for type_office in TypeOffice.objects.using(using).filter(nom__in=PROGRAMMES):
            modele = ProgrammeType.objects.using(using).create(type=type_office)
            moments = PROGRAMMES[type_office.nom]
            regles = REGLES_MESSE if moments is MESSE else {}
            for nom in moments:
                moment = Moment.objects.using(using).get(nom=nom)
                LigneType.objects.using(using).create(programme=modele, moment=moment, **regles.get(nom, {}))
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
