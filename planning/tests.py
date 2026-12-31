import re
from unittest import mock
from datetime import date, datetime, time, timedelta
from importlib import import_module
from io import StringIO
from uuid import uuid4

from django.apps import apps
from django.contrib.auth.models import Group, Permission
from django.contrib.messages import get_messages
from django.core import mail
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.timezone import localtime, make_aware, now

from socle import donnees
from socle.apps import MAITRE, TECHNIQUE
from socle.depart import anonymiser
from socle.droits import droits, titulaires
from socle.models import LIMITES, Instance, Journal, Lieu, Notification, Utilisateur
from socle.tests import Base, avec_mail

from . import masse
from .apps import installer
from .avis import en_attente
from .charge import depassements
from .langues import plusieurs_langues, une_lecture_par_page
from .models import LANGUES, Absence, AvisEnAttente, BesoinType, Candidature, Exterieur, Fonction, GroupeOffice, Habitude, Office, Poste, TypeOffice
from .forms import OfficeCreationForm
from .views import ouverts_exterieur, peut_postuler

CHEF = "Chantre principal / chef de chœur"


def contenu_complet():
    """L'instance livrée ne garde que les messes, l'animateur et l'organiste : les tests ont besoin d'un plus large choix."""
    fonctions = {n: Fonction.objects.get_or_create(nom=n)[0] for n in (CHEF, "Chantre", "Organiste", "Trompettiste", "Animateur")}
    for ordre, nom in enumerate(("Animateur", CHEF, "Organiste", "Chantre", "Trompettiste")):
        Fonction.objects.filter(nom=nom).update(ordre=ordre)
    fonctions[CHEF].inclut.add(fonctions["Chantre"])
    Fonction.objects.filter(nom=CHEF).update(compose=True)
    Group.objects.get(name="Chantre").fonctions.add(fonctions["Chantre"])
    chef, chantre, orgue, trompette = (fonctions[n] for n in (CHEF, "Chantre", "Organiste", "Trompettiste"))
    types = {
        "Messe": (60, "Messes", [1, 0, 1, 0]),
        "Messe internationale": (90, "Messes internationales", [1, 2, 1, 0]),
        "Vêpres": (30, "", [1, 0, 1, 0]),
        "Adoration eucharistique": (60, "Adorations eucharistiques", [1, 0, 1, 0]),
        "Procession eucharistique": (90, "Processions eucharistiques", [1, 2, 1, 0]),
        "Procession mariale": (60, "Processions mariales", [1, 2, 0, 0]),
    }
    for nom, (duree, pluriel, besoins) in types.items():
        type_office = TypeOffice.objects.get_or_create(nom=nom, defaults={"duree": duree, "pluriel": pluriel})[0]
        type_office.regler_besoins({**dict(zip((chef, chantre, orgue, trompette), besoins)), fonctions["Animateur"]: 0})


class PlanningBase(Base):
    def setUp(self):
        super().setUp()
        contenu_complet()
        self.messe = TypeOffice.objects.get(nom="Messe")
        self.entrer(self.compte("maitre@exemple.org", modele=MAITRE))

    def creer(self, jour="2027-03-07", heure="10:30", **champs):
        donnees = {"type": self.messe.pk, "date": jour, "heure": heure} | champs
        self.reponse = self.client.post(reverse("office_creer"), donnees)
        return list(Office.objects.all())

    def modifier(self, office, **champs):
        form = self.client.get(reverse("office_modifier", args=[office.pk])).context["form"]
        donnees = {c.name: c.value() for c in form if c.value() is not None} | champs
        donnees = {n: v for n, v in donnees.items() if v is not False}
        reponse = self.client.post(reverse("office_modifier", args=[office.pk]), donnees)
        self.assertRedirects(reponse, reverse("office", args=[office.pk]))


class LieuxTests(PlanningBase):
    """Deux offices en même temps dans le même lieu, ou dans deux lieux liés : un avertissement, jamais un refus."""

    PRIS = "est déjà pris au même moment"

    def setUp(self):
        super().setUp()
        self.eglise, self.crypte, self.salle = (Lieu.objects.create(nom=nom) for nom in ("Église", "Crypte", "Salle"))
        self.eglise.occupe_aussi.add(self.crypte)
        self.crypte.occupe_aussi.add(self.salle)

    def ajouter(self, lieu, heure="10:30", **champs):
        avant = set(Office.objects.values_list("pk", flat=True))
        self.creer("2100-03-07", heure, lieu=lieu.pk, **champs)
        self.avis = " ".join(str(m) for m in get_messages(self.reponse.wsgi_request))
        return list(Office.objects.exclude(pk__in=avant).order_by("debut"))

    def test_sens_unique_et_sans_enchainement(self):
        e, c, s = self.eglise.pk, self.crypte.pk, self.salle.pk
        self.assertEqual(Lieu.occupants(), {e: {e}, c: {c, e}, s: {s, c}})

    def test_creation(self):
        self.assertEqual(len(self.ajouter(self.eglise, titre="Baptême")), 1)
        self.assertNotIn(self.PRIS, self.avis)
        for lieu, attendu in ((self.eglise, True), (self.crypte, True), (self.salle, False)):
            Office.objects.exclude(titre="Baptême").delete()
            [office] = self.ajouter(lieu)  # créé dans tous les cas
            self.assertEqual(self.PRIS in self.avis, attendu, lieu)
            self.client.get(reverse("office", args=[office.pk]))  # le message de création est lu
            page = self.client.get(reverse("office", args=[office.pk]))
            self.assertEqual(self.PRIS in page.content.decode(), attendu, lieu)
        Office.objects.exclude(titre="Baptême").delete()
        self.ajouter(self.eglise, "11:30")  # à la suite : rien à dire
        self.assertNotIn(self.PRIS, self.avis)

    def test_lieu_lie_deja_occupe(self):
        self.ajouter(self.crypte, titre="Baptême")
        self.ajouter(self.eglise)
        self.assertIn("Crypte (Baptême)", self.avis)

    def test_deplacement_et_retablissement(self):
        self.ajouter(self.eglise)
        [office] = self.ajouter(self.crypte, "17:00")
        self.assertNotIn(self.PRIS, self.avis)
        self.modifier(office, heure="10:45")
        office.refresh_from_db()
        self.assertEqual(localtime(office.debut).hour, 10)
        page = lambda: self.client.get(reverse("office", args=[office.pk])).content.decode()  # noqa: E731
        self.assertIn(self.PRIS, page())
        self.client.post(reverse("office_annuler", args=[office.pk]), {"annule": "1"})
        self.assertNotIn(self.PRIS, page())
        reponse = self.client.post(reverse("office_annuler", args=[office.pk]), {"annule": "0"})
        self.assertIn(self.PRIS, " ".join(str(m) for m in get_messages(reponse.wsgi_request)))

    def test_serie_et_apercu(self):
        serie = {"repetition": "jour", "occurrences": 7}
        self.assertEqual(len(self.ajouter(self.eglise, **serie)), 7)
        donnees = {"type": self.messe.pk, "date": "2100-03-07", "heure": "10:30", "lieu": self.crypte.pk} | serie
        apercu = self.client.post(reverse("office_apercu"), donnees)
        self.assertContains(apercu, "et 2 autres")
        self.assertEqual(Office.objects.count(), 7)
        self.assertEqual(len(self.ajouter(self.crypte, **serie)), 7)
        self.assertIn("et 2 autres", self.avis)

    def test_brouillon_non_revele(self):
        self.ajouter(self.eglise, titre="Messe du secret")
        [office] = self.ajouter(self.crypte)
        Office.objects.filter(pk=office.pk).update(publie=True)
        adresse = reverse("office", args=[office.pk])
        self.entrer(self.compte("m@exemple.org", "voir_planning", "modifier_office"))
        self.assertContains(self.client.get(adresse), "Église (occupé)")
        self.assertNotContains(self.client.get(adresse), "Messe du secret")
        self.entrer(self.compte("v@exemple.org", "voir_planning"))
        self.assertNotContains(self.client.get(adresse), self.PRIS)


def jours(offices):
    return [localtime(o.debut).date().isoformat() for o in offices]


class DepartTests(Base):
    def test_instance_neuve_minimale(self):
        self.assertEqual(list(TypeOffice.objects.values_list("nom", flat=True)), ["Messe"])
        self.assertEqual(list(Fonction.objects.values_list("nom", flat=True)), ["Animateur", "Organiste"])


class InstallationTests(PlanningBase):
    def test_droits_des_modeles(self):
        self.assertEqual(droits(self.compte("c@exemple.org", modele="Chantre")), {"planning.voir_planning", "planning.se_proposer", "repertoire.voir_partitions"})

    def test_redemarrer_ne_redonne_rien(self):
        Group.objects.get(name="Chantre").permissions.clear()
        TypeOffice.objects.all().delete()
        installer(using="default", plan=[])
        self.assertFalse(Group.objects.get(name="Chantre").permissions.exists())
        self.assertFalse(TypeOffice.objects.exists())


class CreationTests(PlanningBase):
    def test_reprend_les_valeurs_du_type(self):
        self.messe.lieu = Lieu.objects.create(nom="Chapelle")
        self.messe.save()
        [office] = self.creer()
        self.assertEqual((office.duree, office.lieu, office.publie, office.serie), (60, self.messe.lieu, False, None))
        self.assertEqual(office.besoins(), self.messe.besoins())

    def test_chaque_semaine_garde_l_heure_locale(self):
        offices = self.creer(repetition="semaine", jusqu_au="2027-04-04")  # changement d'heure le 28 mars
        self.assertEqual(jours(offices), ["2027-03-07", "2027-03-14", "2027-03-21", "2027-03-28", "2027-04-04"])
        self.assertEqual({localtime(o.debut).hour for o in offices}, {10})
        self.assertEqual(Poste.objects.count(), 10)

    def test_sans_fin_un_an(self):
        dates = jours(self.creer(repetition="semaine"))
        self.assertEqual((len(dates), dates[-1]), (53, "2028-03-05"))

    def test_autres_repetitions(self):
        attendus = {
            "jour": ("2027-03-06", "2027-03-08", ["2027-03-06", "2027-03-07", "2027-03-08"]),
            "sauf_dimanche": ("2027-03-06", "2027-03-08", ["2027-03-06", "2027-03-08"]),
            "quinzaine": ("2027-03-07", "2027-04-04", ["2027-03-07", "2027-03-21", "2027-04-04"]),
            "rang": ("2027-03-07", "2027-05-31", ["2027-03-07", "2027-04-04", "2027-05-02"]),
            "dernier": ("2027-03-28", "2027-05-31", ["2027-03-28", "2027-04-25", "2027-05-30"]),
        }
        for regle, (debut, fin, dates) in attendus.items():
            with self.subTest(regle):
                Office.objects.all().delete()
                self.assertEqual(jours(self.creer(debut, repetition=regle, jusqu_au=fin)), dates)

    def test_refus(self):
        for champs in (
            {"repetition": "semaine", "jusqu_au": "2027-03-01"},
            {"repetition": "semaine", "jusqu_au": "2028-04-01"},
            {"repetition": "dernier", "jusqu_au": "2027-06-01"},
            {"jour": "2027-03-28", "heure": "02:30"},  # heure sautée
            {"jour": "0001-01-01"},
            {"duree": "0"},
        ):
            with self.subTest(champs):
                self.assertEqual(self.creer(**champs), [])
                self.assertEqual(self.reponse.status_code, 200)


class LanguesTests(PlanningBase):
    def setUp(self):
        super().setUp()
        Instance.objects.update(langues_offices=True)

    def test_creer_et_afficher(self):
        offices = self.creer(langues=["IT", "FR"], repetition="semaine", jusqu_au="2027-03-21")
        self.assertEqual({o.langues for o in offices}, {"FR IT"})  # l'ordre de la liste, pas celui des clics
        office = offices[0]
        self.assertEqual(str(office), "Messe (FR, IT)")
        self.assertContains(self.client.get(reverse("office", args=[office.pk])), "Français, Italien")
        for vue in ("view=month", "view=week", f"view=month&type={office.type_id}"):
            self.assertContains(self.client.get(f"{reverse('planning')}?{vue}&date=2027-03-07"), "(FR, IT)")

    def test_modifier(self):
        a, b, c = self.creer(langues=["IT"], repetition="semaine", jusqu_au="2027-03-21")
        Office.objects.filter(pk=c.pk).update(titre="Rameaux")
        self.modifier(a, titre="Fête")
        self.assertEqual(list(Office.objects.values_list("langues", flat=True)), ["IT", "IT", "IT"])
        self.modifier(b, langues=["EN", "ES"], suivants="on")
        self.assertEqual([str(o) for o in Office.objects.all()], ["Fête (IT)", "Messe (ES, EN)", "Rameaux (ES, EN)"])
        self.modifier(b, langues=[])
        self.assertEqual(str(Office.objects.get(pk=b.pk)), "Messe")

    def test_celles_du_type(self):
        [avant] = self.creer()
        page = self.client.get(reverse("type_modifier", args=[self.messe.pk]))
        donnees = {c.name: c.value() for c in page.context["form"] if c.value() is not None}
        self.client.post(reverse("type_modifier", args=[self.messe.pk]), donnees | {"langues": ["LA", "FR"]})
        self.messe.refresh_from_db()
        self.assertEqual(self.messe.langues, "FR LA")
        self.assertEqual(Office.objects.get(pk=avant.pk).langues, "")  # les offices déjà créés ne changent pas
        self.assertEqual(self.creer("2027-03-14")[-1].langues, "FR LA")
        self.assertEqual(self.creer("2027-03-21", langues=["IT"])[-1].langues, "IT")

    def test_les_boutons_du_planning_passent_en_icone(self):
        page = self.client.get(reverse("planning"))
        for icone, texte in (("oeil", "Publier"), ("corbeille", "Supprimer"), ("plus", "Nouvel office")):
            self.assertContains(page, f'#{icone}"/></svg><span>{texte}</span></a>')

    def test_le_planning_tait_les_langues_habituelles(self):
        TypeOffice.objects.filter(pk=self.messe.pk).update(langues="FR IT")
        [habituel] = self.creer("2027-03-07")
        self.creer("2027-03-14", langues=["EN"])
        for affichage in TypeOffice.Affichage.values:
            TypeOffice.objects.filter(pk=self.messe.pk).update(affichage=affichage)
            for vue, jour in (("month", "2027-03-07"), ("week", "2027-03-07"), (f"month&type={self.messe.pk}", "2027-03-07")):
                with self.subTest(affichage=affichage, vue=vue):
                    page = self.client.get(f"{reverse('planning')}?view={vue}&date={jour}")
                    self.assertNotContains(page, "(FR, IT)</")
                    if vue != "week":
                        self.assertContains(page, "(EN)</")
            self.assertContains(self.client.get(f"{reverse('planning')}?view=week&date=2027-03-14"), "(EN)</")
        self.assertEqual(str(Office.objects.get(pk=habituel.pk)), "Messe (FR, IT)")  # ailleurs, toujours données
        self.assertContains(self.client.get(reverse("office", args=[habituel.pk])), "Français, Italien")

    def test_defauts_du_type_pour_le_formulaire(self):
        self.messe.lieu = Lieu.objects.create(nom="Crypte")
        self.messe.save()
        form = OfficeCreationForm()
        self.assertEqual(form.defauts()[self.messe.pk]["aides"]["lieu"], "Si vide : celui du type (Crypte)")

    def test_meme_texte_sous_chaque_champ_herite(self):
        self.messe.langues = "FR IT"
        self.messe.save()
        page = self.client.get(reverse("office_creer") + f"?type={self.messe.pk}").content.decode()
        for valeur in ("Messe", "60", "aucun"):
            self.assertIn(f"Si vide : celui du type ({valeur})", page)
        self.assertNotIn("data-defaut", self.fichier("planning/static/planning/creation.js"))
        self.assertNotIn("celles du type", page)
        [office] = self.creer()
        page = self.client.get(reverse("office_modifier", args=[office.pk]))
        self.assertContains(page, "Si vide : celui du type (Messe)")

    def test_langues_du_type_cochees_sans_texte_d_aide(self):
        Instance.objects.update(langues_offices=True)
        self.messe.langues = "FR IT"
        self.messe.save()
        page = self.client.get(reverse("office_creer") + f"?type={self.messe.pk}")
        self.assertEqual([c.data["value"] for c in page.context["form"]["langues"] if c.data["selected"]], ["FR", "IT"])
        self.assertNotContains(page, "Français, Italien")
        self.assertEqual(page.context["form"].defauts()[self.messe.pk]["langues"], ["FR", "IT"])

    def test_ordre_du_programme_choisi_a_la_creation(self):
        from repertoire.models import Moment, Programme, ProgrammeType

        entree, envoi = Moment.objects.get(nom="Entrée"), Moment.objects.get(nom="Envoi")
        modele = ProgrammeType.objects.get_or_create(type=self.messe)[0]
        modele.remplacer([entree, envoi])
        page = self.client.get(reverse("office_creer"))
        self.assertContains(page, f'<template data-moment="{envoi.pk}">')
        self.assertEqual(page.context["form"].defauts()[self.messe.pk]["programme"], [entree.pk, envoi.pk])
        self.creer(moments=[entree.pk, envoi.pk])  # inchangé : le programme suivra celui du type à son ouverture
        self.assertFalse(Programme.objects.exists())
        Office.objects.all().delete()
        [office] = self.creer(moments=[envoi.pk, entree.pk])
        self.assertEqual([x.moment for x in office.programme.ligne_set.all()], [envoi, entree])
        page = self.client.get(reverse("programme_composer", args=[office.pk])).content.decode()
        self.assertLess(page.index(f'value="{envoi.pk}" selected'), page.index(f'value="{entree.pk}" selected'))
        refus = self.client.post(reverse("office_creer"), {"type": self.messe.pk, "moments": [envoi.pk, entree.pk]})
        self.assertEqual(refus.context["form"].moments_choisis(), [envoi, entree])

    def test_repetition_rangee_en_francais_courant(self):
        page = self.client.get(reverse("office_creer")).content.decode()
        self.assertNotIn("quantième", page)
        self.assertIn('class="rangee"', page)
        self.assertIn('name="repetition" value="" checked', page)
        donnees = {"type": self.messe.pk, "date": "2027-03-07", "heure": "10:30", "repetition": "personnalisee", "jusqu_au": "2027-03-01"}
        self.assertContains(self.client.post(reverse("office_creer"), donnees), 'value="personnalisee" checked')

    def fichier(self, chemin):
        from django.conf import settings

        return (settings.BASE_DIR / chemin).read_text()

    def test_langues_etendues_et_choix_a_cocher(self):
        self.assertEqual(list(LANGUES)[:6], ["FR", "IT", "ES", "EN", "DE", "NL"])  # les six principales, montrées avant le « + »
        self.assertIn("RU", LANGUES)
        page = self.client.get(reverse("office_creer")).content.decode()
        self.assertLess(page.index("Néerlandais"), page.index("<details><summary"))  # principales avant le « + »
        self.assertGreater(page.index("Portugais"), page.index("<details><summary"))
        self.assertContains(self.client.get(reverse("office_creer")), 'data-filtre')
        self.assertEqual(self.creer(langues=["RU", "FR"])[0].langues, "FR RU")

    def test_langue_inconnue(self):
        donnees = {"type": self.messe.pk, "date": "2027-03-07", "heure": "10:30", "langues": ["XX"]}
        self.client.post(reverse("office_creer"), donnees)
        self.assertFalse(Office.objects.exists())


class LangueUniqueTests(PlanningBase):
    def test_eteinte_a_l_installation_allumee_a_la_mise_a_jour(self):
        self.assertEqual(Instance.objects.values_list("langues_offices", "langue_unique").get(), (False, "FR"))
        import_module("socle.migrations.0059_langues_offices").garder_allumee(apps, None)
        self.assertTrue(Instance.objects.get().langues_offices)

    def test_reglage(self):
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        url = reverse("reglages_general")
        champs = {c.name: c.value() for c in self.client.get(url).context["form"] if c.value() is not None and c.value() is not False}
        self.client.post(url, champs | {"langue_unique": "XX"})
        self.assertEqual(Instance.objects.get().langue_unique, "FR")
        self.assertRedirects(self.client.post(url, champs | {"langues_offices": "on", "langue_unique": "IT"}), url)
        self.assertEqual(Instance.objects.values_list("langues_offices", "langue_unique").get(), (True, "IT"))

    def test_allumer_donne_la_langue_unique_aux_types_sans_langue(self):
        [office] = self.creer()
        latin = TypeOffice.objects.create(nom="Latin", duree=60, langues="LA")
        self.entrer(self.compte("ana@exemple.org", "modifier_instance"))
        url = reverse("reglages_general")
        champs = {c.name: c.value() for c in self.client.get(url).context["form"] if c.value() is not None and c.value() is not False}
        self.client.post(url, champs)
        self.assertEqual(TypeOffice.objects.get(pk=self.messe.pk).langues, "")  # option éteinte : rien ne change
        self.client.post(url, champs | {"langues_offices": "on", "langue_unique": "IT"})
        office, latin = Office.objects.get(pk=office.pk), TypeOffice.objects.get(pk=latin.pk)
        self.assertEqual((office.langues, office.type.langues, office.initiales_inhabituelles, latin.langues), ("FR", "FR", "", "LA"))
        TypeOffice.objects.filter(pk=self.messe.pk).update(langues="")
        self.client.post(url, champs | {"langues_offices": "on"})
        self.assertEqual(TypeOffice.objects.get(pk=self.messe.pk).langues, "")  # déjà allumée : « aucune » est un choix

    def test_offices_crees_dans_la_langue_unique(self):
        Instance.objects.update(langue_unique="IT")
        TypeOffice.objects.filter(pk=self.messe.pk).update(langues="FR LA")
        for url in (reverse("office_creer"), reverse("type_creer"), reverse("type_modifier", args=[self.messe.pk])):
            self.assertNotIn("langues", self.client.get(url).context["form"].fields)
        offices = self.creer(langues=["EN"], repetition="semaine", jusqu_au="2027-03-14")
        self.assertEqual([o.langues for o in offices], ["IT", "IT"])

    def test_rien_d_affiche_ni_d_efface(self):
        [office] = self.creer()
        Office.objects.update(langues="FR LA")
        TypeOffice.objects.filter(pk=self.messe.pk).update(langues="IT")
        self.modifier(office, titre="Fête", langues=["EN"])
        page = self.client.get(reverse("type_modifier", args=[self.messe.pk]))
        self.client.post(reverse("type_modifier", args=[self.messe.pk]), {c.name: c.value() for c in page.context["form"] if c.value() is not None})
        office.refresh_from_db()
        self.assertEqual((str(office), office.langues, office.type.langues), ("Fête", "FR LA", "IT"))
        self.assertNotContains(self.client.get(reverse("office", args=[office.pk])), "Latin")
        for vue in ("month", "week"):
            self.assertNotContains(self.client.get(f"{reverse('planning')}?view={vue}&date=2027-03-07"), "(FR, LA)")
        Instance.objects.update(langues_offices=True)
        self.assertEqual(str(office), "Fête (FR, LA)")

    def test_un_seul_acces_a_la_base_par_page(self):
        def page(_requete):
            with self.assertNumQueries(1):
                self.assertEqual([plusieurs_langues(), plusieurs_langues()], [False, False])

        une_lecture_par_page(page)(None)


class ModificationTests(PlanningBase):
    def setUp(self):
        super().setUp()
        self.offices = self.creer(repetition="semaine", jusqu_au="2027-03-28")

    def test_seul(self):
        organiste = Fonction.objects.get(nom="Organiste")
        self.modifier(self.offices[1], titre="Fête", **{f"besoin_{organiste.pk}": 0})
        self.assertEqual([str(o) for o in Office.objects.all()], ["Messe", "Fête", "Messe", "Messe"])
        self.assertNotIn(organiste, self.offices[1].besoins())
        self.assertIn(organiste, self.offices[2].besoins())

    def test_avec_les_suivants_sans_ecraser_leurs_particularites(self):
        Office.objects.filter(pk=self.offices[2].pk).update(titre="Rameaux")
        trompettiste = Fonction.objects.get(nom="Trompettiste")
        champs = {"date": "2027-03-13", "heure": "18:00", "suivants": "on", f"besoin_{trompettiste.pk}": 2}
        self.modifier(self.offices[1], **champs)
        offices = list(Office.objects.all())
        self.assertEqual(jours(offices), ["2027-03-07", "2027-03-13", "2027-03-20", "2027-03-27"])
        self.assertEqual([localtime(o.debut).hour for o in offices], [10, 18, 18, 18])
        self.assertEqual([o.besoins().get(trompettiste, 0) for o in offices], [0, 2, 2, 2])
        self.assertEqual(offices[2].titre, "Rameaux")

    def test_supprimer(self):
        self.client.post(reverse("office_supprimer", args=[self.offices[0].pk]), {"portee": "un"})
        self.assertEqual(Office.objects.count(), 3)
        self.client.post(reverse("office_supprimer", args=[self.offices[2].pk]), {"portee": "suivants", "confirmer": "on"})
        self.assertEqual(list(Office.objects.all()), [self.offices[1]])

    def test_supprimer_toute_la_serie_demande_une_verification(self):
        url = reverse("office_supprimer", args=[self.offices[2].pk])
        self.assertContains(self.client.post(url, {"portee": "tous"}), "Cochez cette case")
        self.assertEqual(Office.objects.count(), 4)
        self.client.post(url, {"portee": "tous", "confirmer": "on"})
        self.assertFalse(Office.objects.exists())

    def test_supprimer_les_offices_d_un_type(self):
        vepres = TypeOffice.objects.get(nom="Vêpres")
        Office.objects.filter(pk=self.offices[1].pk).update(type=vepres)
        url = reverse("offices_supprimer")
        choix = {"type": self.messe.pk, "from": "2027-03-01", "to": "2027-03-21"}
        self.assertEqual(self.client.get(url, choix).context["offices"], [self.offices[0], self.offices[2]])
        self.client.post(url, choix | {"nombre": 2})  # sans confirmer
        self.client.post(url, choix | {"nombre": 1, "confirmer": "on"})  # la liste a changé
        self.assertEqual(Office.objects.count(), 4)
        self.client.post(url, choix | {"nombre": 2, "confirmer": "on"})
        self.assertEqual(list(Office.objects.all()), [self.offices[1], self.offices[3]])

    def test_objets_utilises(self):
        lieu = Lieu.objects.create(nom="Chapelle")
        Office.objects.update(lieu=lieu)
        for nom, objet in (
            ("lieu_supprimer", lieu),
            ("type_supprimer", self.messe),
            ("fonction_supprimer", Fonction.objects.get(nom="Organiste")),
        ):
            with self.subTest(nom):
                reponse = self.client.post(reverse(nom, args=[objet.pk]), follow=True)
                self.assertContains(reponse, "encore utilisé")
                self.assertTrue(type(objet).objects.filter(pk=objet.pk).exists())


class VisibiliteTests(PlanningBase):
    def test_brouillons_et_publication(self):
        offices = self.creer(repetition="semaine", jusqu_au="2027-03-21")
        Office.objects.filter(pk=offices[1].pk).update(annule=True)
        self.client.post(reverse("publier"), {"from": "2027-03-07", "to": "2027-03-14", "nombre": 1})
        self.assertEqual(list(Office.objects.filter(publie=True)), [offices[0]])
        self.entrer(self.compte("c@exemple.org", modele="Chantre"))
        page = self.client.get(reverse("planning"), {"view": "month", "date": "2027-03-15"})
        self.assertEqual([o for _, _, liste in page.context["jours"] for o in liste], [offices[0]])
        self.assertEqual(self.client.get(reverse("office", args=[offices[0].pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("office", args=[offices[2].pk])).status_code, 404)

    def test_modifier_exige_de_voir(self):
        [office] = self.creer()
        self.entrer(self.compte("c@exemple.org", "modifier_office", "voir_planning"))
        self.assertEqual(self.client.get(reverse("office_modifier", args=[office.pk])).status_code, 404)

    def test_semaine(self):
        debut = make_aware(datetime(2027, 3, 14, 23, 30))  # dimanche tard, déjà proche de lundi
        office = Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1))
        contexte = self.client.get(reverse("planning"), {"date": "2027-03-10"}).context
        jours_affiches = {j: offices for j, _, offices in contexte["jours"]}
        self.assertEqual(len(jours_affiches), 7)
        self.assertEqual(jours_affiches[date(2027, 3, 14)], [office])

    def test_date_invalide(self):
        for valeur in ("x", "0001-01-01", "9999-12-31"):
            with self.subTest(valeur):
                self.assertEqual(self.client.get(reverse("planning"), {"date": valeur}).status_code, 200)

    def test_annuler_puis_retablir(self):
        [office] = self.creer()
        for valeur in ("1", "0"):
            self.client.post(reverse("office_annuler", args=[office.pk]), {"annule": valeur, "motif": "travaux"})
            office.refresh_from_db()
            self.assertEqual(office.motif_annulation, "travaux" if valeur == "1" else "")
            self.assertEqual(office.annule, valeur == "1")

    def test_offices_du_jour_dans_l_ordre(self):
        for heure in (21, 15, 10):
            debut = make_aware(datetime(2027, 3, 10, heure))
            Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1), publie=True)
        self.entrer(self.compte("tri@exemple.org", "voir_planning"))
        for vue in ("month", "week"):
            jours = self.client.get(reverse("planning"), {"view": vue, "date": "2027-03-10"}).context["jours"]
            [offices] = [offices for _j, _l, offices in jours if offices]
            self.assertEqual([localtime(o.debut).hour for o in offices], [10, 15, 21])

    def test_menu_selon_les_droits(self):
        self.entrer(self.compte("menu@exemple.org", "gerer_types"))
        menu = self.client.get(reverse("fonction_creer")).context["menu"]
        self.assertEqual([(str(titre), [e["nom"] for e in groupe]) for titre, groupe in menu], [("", ["accueil", "absences", "notifications"]), ("Organisation", ["fonctions", "types"])])
        self.assertEqual([e["nom"] for _titre, groupe in menu for e in groupe if e["ici"]], ["fonctions"])


class PeriodeTests(PlanningBase):
    def test_selecteur(self):
        planning = reverse("planning")
        courant = self.client.get(planning, {"view": "month"}).content.decode()
        self.assertIn(">Aujourd&#x27;hui</a>", courant)
        self.assertIn('aria-current="date"', courant)
        self.assertNotIn('class="retour-jour"', courant)
        loin = self.client.get(planning, {"view": "month", "date": "2100-03-10"}).content.decode()
        self.assertIn('aria-current="page">Mars</a>', loin)
        self.assertIn("‹ Février", loin)
        self.assertIn("Avril ›", loin)
        self.assertIn('class="retour-jour"', loin)
        self.assertIn("‹ Sem. 9", self.client.get(planning, {"date": "2100-03-10"}).content.decode())
        self.assertIn("Cette semaine", self.client.get(planning).content.decode())


class MoisTests(PlanningBase):
    def setUp(self):
        super().setUp()
        self.chef, self.orgue = Fonction.objects.all()[:2]
        self.vepres = TypeOffice.objects.get(nom="Vêpres")

    def office(self, jour, heure, type_office=None, **champs):
        debut = make_aware(datetime(2100, 3, jour, *heure))
        office = Office.objects.create(
            type=type_office or self.messe, debut=debut, fin=debut + timedelta(hours=1), publie=True, **champs
        )
        office.regler_besoins({self.chef: 1, self.orgue: 1})
        return office

    def page(self, **parametres):
        return self.client.get(reverse("planning"), {"view": "month", "date": "2100-03-01"} | parametres)

    def cases(self, jour, **parametres):
        return [cases for _c, cases in self.page(**parametres).context["lignes"][jour - 1]["cases"]]

    def test_une_colonne_par_horaire_regulier(self):
        for jour in range(1, 5):
            self.office(jour, (10, 0))
            self.office(jour, (17, 30))
        nuit = self.office(6, (23, 30), titre="Messe de la nuit")
        self.office(7, (15, 0), self.vepres)
        colonnes = self.page().context["colonnes"]
        self.assertEqual([(c.type.nom, c.heure) for c in colonnes], [("Messe", "10:00"), ("Vêpres", ""), ("Messe", "17:30")])  # vêpres à 15 h
        dix, _v, soir = self.cases(6)  # l'horaire inhabituel rejoint le plus proche, signalé
        self.assertEqual((dix, soir[0]["office"], soir[0]["inhabituel"]), ([], nuit, True))
        self.assertContains(self.page(), "23:30 Messe de la nuit")

    def test_case_vide_et_passe(self):
        for jour in range(1, 5):
            self.office(jour, (10, 0))
        lien = f"{reverse('office_creer')}?date=2100-03-09&amp;type={self.messe.pk}"
        self.assertContains(self.page(), lien)
        form = self.client.get(lien.replace("&amp;", "&")).context["form"]
        self.assertEqual([form[n].value() for n in ("date", "type", "heure")], ["2100-03-09", str(self.messe.pk), None])
        self.assertContains(self.page(view="week"), f"{reverse('office_creer')}?date=2100-03-01")
        Office.objects.all().delete()
        ancien = make_aware(datetime(2020, 3, 4, 10))
        office = Office.objects.create(type=self.messe, debut=ancien, fin=ancien + timedelta(hours=1), publie=True)
        office.regler_besoins({self.chef: 1, self.orgue: 1})
        office.poste_set.first().affecter(self.compte("ana@exemple.org"))
        page = self.page(date="2020-03-01")
        self.assertEqual((page.context["a_pourvoir"], page.context["personnes"], office.poste_set.vacants().count()), (0, [], 1))
        self.assertNotContains(page, reverse("office_creer") + "?date=2020-03-05")

    def test_tout_le_passe_est_estompe(self):
        hier = now() - timedelta(days=1)
        passe = Office.objects.create(type=self.messe, debut=hier, fin=hier + timedelta(hours=1), publie=True)
        demain = now() + timedelta(days=1)
        futur = Office.objects.create(type=self.messe, debut=demain, fin=demain + timedelta(hours=1), publie=True)
        for vue in ("month", "week"):
            for office, estompe in ((passe, True), (futur, False)):
                page = self.page(view=vue, date=localtime(office.debut).date().isoformat()).content.decode()
                balise = re.search(rf'<[^>]*id="o{office.pk}"[^>]*>', page)[0]
                self.assertEqual("passe" in balise, estompe, (vue, balise))

    def test_semaine_un_bloc_par_jour(self):
        self.office(1, (10, 0))
        self.office(1, (17, 30))
        page = self.page(view="week")
        self.assertContains(page, "<tbody", 7)
        self.assertContains(page, 'scope="rowgroup" rowspan="2"', 1)

    def test_le_reste_de_l_equipe_est_compte(self):
        for jour in range(1, 5):
            grand = self.office(jour, (10, 0))
        grand.regler_besoins({self.chef: 3})
        [[case]] = self.cases(4)
        self.assertEqual([rang for _p, rang in case["cellules"]], [0, 0, 2, 2])
        self.assertEqual(len([p for p, _r in case["cellules"] if p]), 4)

    def test_propre_ligne_et_annulation(self):
        TypeOffice.objects.filter(pk=self.vepres.pk).update(affichage="ligne")
        self.office(1, (10, 0))
        self.office(1, (18, 0), self.vepres, annule=True, motif_annulation="travaux")
        page = self.page()
        self.assertEqual([c.type for c in page.context["colonnes"]], [self.messe])
        self.assertContains(page, "Pas d'office : travaux")
        self.assertEqual(page.context["a_pourvoir"], 2)

    def test_retour_a_la_derniere_page(self):
        office = self.office(1, (10, 0))
        self.page(type=self.messe.pk)
        retour = self.client.get(reverse("office", args=[office.pk])).context["retour"]
        self.assertIn(f"type={self.messe.pk}", retour)
        self.assertTrue(retour.endswith(f"#o{office.pk}"))
        retour = retour.split("#")[0]
        self.assertRedirects(self.client.post(reverse("office_supprimer", args=[office.pk])), retour)

    def test_onglets_et_page_d_un_type(self):
        self.office(1, (10, 0))
        self.office(2, (18, 0), self.vepres)
        TypeOffice.objects.filter(pk=self.vepres.pk).update(groupe=GroupeOffice.objects.create(nom="Office des heures"))
        self.assertEqual([nom for _c, nom, _i in self.page().context["onglets"]], ["Messes", "Office des heures"])
        page = self.page(type=self.vepres.pk)
        self.assertEqual([o.type for o in page.context["offices"]], [self.vepres])
        self.assertEqual(page.context["fonctions"], [self.chef, self.orgue])
        self.assertEqual([ici for _c, _n, ici in page.context["onglets"]], [False, True])
        for inconnu in ("x", "999999"):
            self.assertEqual(len(self.page(type=inconnu).context["offices"]), 2)

    def test_changer_l_affectation_sur_place(self):
        ana = self.compte("ana@exemple.org")
        self.chef.personnes.add(ana)
        poste = self.office(1, (10, 0)).poste_set.first()
        url, ici = reverse("poste_affecter", args=[poste.pk]), reverse("planning") + "?view=month"
        self.assertContains(self.client.get(url, {"next": ici}), ana.style)
        self.assertRedirects(self.client.post(url, {"titulaire": f"u{ana.pk}", "next": ici}), ici)
        poste.refresh_from_db()
        self.assertEqual(poste.personne, ana)
        ailleurs = self.client.post(url, {"titulaire": "", "next": "https://exemple.org/"})
        self.assertRedirects(ailleurs, reverse("office", args=[poste.office_id]))
        self.assertContains(self.page(view="week"), f'data-poste="{url}"')
        self.entrer(self.compte("bea@exemple.org", "voir_planning"))
        self.assertNotContains(self.page(), "data-poste")

    def test_homonymes_et_compte_des_services(self):
        ana, autre, bea = (self.compte(f"{n}@exemple.org") for n in ("ana", "ana2", "bea"))
        Utilisateur.objects.filter(pk=autre.pk).update(prenom="ana", nom="Zoe")
        for jour, gens in ((1, (ana, autre)), (2, (ana, bea))):
            for poste, personne in zip(self.office(jour, (10, 0)).poste_set.all(), gens):
                poste.affecter(personne)
        personnes = {p["nom"]: (p["homonyme"], p["n"]) for p in self.page().context["personnes"]}
        self.assertEqual(personnes, {"ana Test": (True, 2), "ana Zoe": (True, 1), "bea Test": (False, 1)})


class TypeTests(PlanningBase):
    def test_groupe_cree_depuis_un_type(self):
        adresse = f"{reverse('groupe_creer')}?retour=type"
        self.assertContains(self.client.get(reverse("type_creer")), f'href="{adresse}"')
        reponse = self.client.post(adresse, {"nom": "Veillées"})
        self.assertRedirects(reponse, f"{reverse('type_creer')}?group={GroupeOffice.objects.get(nom='Veillées').pk}")

    def test_groupe_cree_depuis_un_type_modifie(self):
        fiche = reverse("type_modifier", args=[self.messe.pk])
        adresse = f"{reverse('groupe_creer')}?retour={self.messe.pk}"
        self.assertContains(self.client.get(fiche), f'href="{adresse}"')
        reponse = self.client.post(adresse, {"nom": "Veillées"})
        groupe = GroupeOffice.objects.get(nom="Veillées")
        self.assertRedirects(reponse, f"{fiche}?group={groupe.pk}")
        self.assertContains(self.client.get(f"{fiche}?group={groupe.pk}"), f'<option value="{groupe.pk}" selected>')

    def test_boutons_des_fonctions_a_icone(self):
        self.assertContains(self.client.get(reverse("fonctions")), "#transferer")

    def test_groupes(self):
        self.client.post(reverse("groupe_creer"), {"nom": "Eucharistie"})
        self.messe.refresh_from_db()
        groupe = self.messe.groupe = GroupeOffice.objects.get()
        self.messe.save()
        [(_g, dedans, ailleurs)] = self.client.get(reverse("types")).context["groupes"]
        self.assertEqual((dedans, self.messe in ailleurs, len(ailleurs)), ([self.messe], False, 5))
        nouveau = f"{reverse('type_creer')}?group={groupe.pk}"
        self.assertContains(self.client.get(reverse("types")), nouveau)
        self.assertContains(self.client.get(nouveau), f'<option value="{groupe.pk}" selected>')
        vepres = TypeOffice.objects.get(nom="Vêpres")
        self.client.post(reverse("types_ranger"), {"groupe": groupe.pk, "types": [vepres.pk]})
        self.client.post(reverse("types_ranger"), {"groupe": "", "types": [self.messe.pk]})
        self.assertEqual(list(groupe.typeoffice_set.all()), [vepres])
        self.client.post(reverse("types_ranger"), {"groupe": groupe.pk, "types": [self.messe.pk]})
        self.client.post(reverse("groupe_supprimer", args=[groupe.pk]))  # les types restent, sans groupe
        self.assertIn(self.messe, self.client.get(reverse("types")).context["sans_groupe"])
        self.assertEqual(self.client.post(reverse("types_ranger"), {"groupe": "x", "types": [self.messe.pk]}).status_code, 404)
        self.assertEqual(self.client.post(reverse("types_ranger"), {"groupe": "", "types": ["x"]}).status_code, 302)

    def test_ordre_des_fonctions(self):
        self.assertEqual([f.ordre for f in Fonction.objects.all()], [0, 1, 2, 3, 4])
        self.assertEqual(Fonction.objects.first().nom, "Animateur")
        [office] = self.creer()
        self.assertEqual([p.fonction.ordre for p in office.poste_set.all()], [1, 2])

    def test_transferer(self):
        [sans_titre], autre = self.creer(), TypeOffice.objects.get(nom="Vêpres")
        Office.objects.filter(pk=sans_titre.pk).update(titre="")
        titre = Office.objects.create(type=self.messe, titre="Patron", debut=sans_titre.debut, fin=sans_titre.fin)
        besoins, url = sans_titre.besoins(), reverse("type_transferer", args=[self.messe.pk])
        self.client.post(url, {"vers": autre.pk, "garder_nom": "on"})  # sans confirmation
        self.client.post(url, {"vers": self.messe.pk, "confirmer": "on"})  # vers lui-même
        self.assertEqual(Office.objects.filter(type=self.messe).count(), 2)
        self.client.post(url, {"vers": autre.pk, "garder_nom": "on", "confirmer": "on"})
        self.assertEqual({(o.type, o.titre) for o in Office.objects.all()}, {(autre, "Messe"), (autre, "Patron")})
        self.assertEqual(sans_titre.besoins(), besoins)
        self.assertEqual(titre.besoins(), {})

    def test_besoins(self):
        organiste, chantre = Fonction.objects.get(nom="Organiste"), Fonction.objects.get(nom="Chantre")
        donnees = {f"besoin_{f.pk}": 0 for f in Fonction.objects.all()} | {f"besoin_{chantre.pk}": 3}
        self.client.post(reverse("type_modifier", args=[self.messe.pk]), {"nom": "Messe", "duree": 45, "affichage": "colonnes"} | donnees)
        self.assertEqual(self.messe.besoins(), {chantre: 3})
        self.assertNotIn(organiste, self.messe.besoins())

    def test_besoins_selon_le_jour(self):
        organiste, chantre = Fonction.objects.get(nom="Organiste"), Fonction.objects.get(nom="Chantre")
        o, c = f"besoin_{organiste.pk}", f"besoin_{chantre.pk}"
        donnees = {"nom": "Messe", "duree": 45, "affichage": "colonnes"} | {f"besoin_{f.pk}": 0 for f in Fonction.objects.all()}
        donnees |= {o: 1, f"{o}-jours": "dimanches", c: 2, f"{c}-jours": "solennites", f"{c}-autres_jours": 1}
        url = reverse("type_modifier", args=[self.messe.pk])
        self.assertEqual(self.client.post(url, donnees | {f"{c}-autres_jours": 99}).status_code, 200)  # refusé
        self.assertRedirects(self.client.post(url, donnees), reverse("types"))
        self.assertContains(self.client.get(url), "Selon le jour")
        self.assertIn("Dimanches", self.client.get(reverse("office_creer")).context["form"].defauts()[self.messe.pk]["aides"][o])
        dimanche, lundi = self.creer("2027-06-13", repetition="jour", occurrences=2)
        self.assertEqual((dimanche.besoins(), lundi.besoins()), ({organiste: 1, chantre: 2}, {chantre: 1}))
        Office.objects.all().delete()
        for office in self.creer("2027-06-13", repetition="jour", occurrences=2, **{o: 1}):  # saisi : le même chaque jour
            self.assertEqual(office.besoins()[organiste], 1)

    def test_serie_avec_programme_choisi_garde_les_regles(self):
        from repertoire.models import LigneType, Moment

        gloria, envoi = Moment.objects.get(nom="Gloria"), Moment.objects.get(nom="Envoi")
        LigneType.objects.filter(moment=gloria).update(jours="dimanches")
        moments = lambda offices: [[x.moment for x in o.programme.ligne_set.all()] for o in offices]  # noqa: E731
        serie = self.creer("2027-06-13", repetition="jour", occurrences=2, moments=[envoi.pk, gloria.pk])
        self.assertEqual(moments(serie), [[envoi, gloria], [envoi]])
        Office.objects.all().delete()
        self.assertEqual(moments(self.creer("2027-06-14", moments=[envoi.pk, gloria.pk])), [[envoi, gloria]])  # office seul : respecté

    def test_reunir_deux_besoins(self):
        tous, dimanches = BesoinType(nombre=1), BesoinType(nombre=1, jours="dimanches")
        tous.reunir(dimanches)
        self.assertEqual((tous.nombre, tous.jours, tous.autres_jours), (2, "dimanches", 1))
        simple = BesoinType(nombre=1)
        simple.reunir(BesoinType(nombre=2))
        self.assertEqual((simple.nombre, simple.regle, simple.autres_jours), (3, "", 0))


class AffectationBase(PlanningBase):
    def setUp(self):
        super().setUp()
        self.responsable = self.entrer(self.compte("resp@exemple.org", modele=MAITRE))
        self.ana = self.compte("ana@exemple.org", modele="Organiste")
        [self.office] = self.creer("2100-03-07")
        Office.objects.update(publie=True)
        self.poste = self.office.poste_set.get(fonction__nom="Organiste")
        self.poste.fonction.personnes.add(self.ana, self.responsable)

    def mode(self, mode):
        Instance.objects.update(mode_affectation=mode)

    def affecter(self, titulaire, poste=None):
        cle = f"{'e' if isinstance(titulaire, Exterieur) else 'u'}{titulaire.pk}" if titulaire else ""
        poste = poste or self.poste
        self.client.post(reverse("poste_affecter", args=[poste.pk]), {"titulaire": cle})
        poste.refresh_from_db()

    def repondre(self, reponse):
        code = self.client.post(reverse("poste_repondre", args=[self.poste.pk]), {"reponse": reponse}).status_code
        self.poste.refresh_from_db()
        return code

    def proposer(self, valeur="1"):
        return self.client.post(reverse("poste_proposer", args=[self.poste.pk]), {"propose": valeur}).status_code

    def avis(self, personne):
        return [n.texte for n in Notification.objects.filter(destinataire=personne).order_by("pk")]


class AffectationTests(AffectationBase):
    def test_d_office(self):
        self.affecter(self.ana)
        self.assertEqual((self.poste.personne, self.poste.confirme), (self.ana, True))
        self.affecter(self.ana)  # sans changement : pas de seconde notification
        self.affecter(None)
        attendu = "Messe, dimanche 7 mars 2100, 10:30"
        self.assertEqual(
            self.avis(self.ana), [f"Votre présence est prévue : {attendu}", f"Votre présence n'est plus prévue : {attendu}"]
        )
        self.assertIsNone(self.poste.titulaire)

    def test_exterieur(self):
        passage = Exterieur.objects.create(nom="De passage")
        passage.competences.add(self.poste.fonction)
        self.mode("confirmer")
        self.affecter(passage)
        self.assertEqual((self.poste.titulaire, self.poste.confirme), (passage, True))
        self.client.post(reverse("exterieur_supprimer", args=[passage.pk]))
        self.assertTrue(Exterieur.objects.exists())
        neuf = Exterieur.objects.create(nom="Jamais venu")
        self.client.post(reverse("exterieur_supprimer", args=[neuf.pk]))
        self.assertFalse(Exterieur.objects.filter(pk=neuf.pk).exists())
        ligne = Journal.objects.get(niveau=Journal.Niveau.WARNING, action="Suppression : extérieur")
        self.assertNotIn("Jamais venu", f"{ligne.cible} {ligne.detail}")

    def test_confirmer_ou_refuser(self):
        self.mode("confirmer")
        self.affecter(self.ana)
        self.assertFalse(self.poste.confirme)
        self.assertEqual(self.repondre("oui"), 404)  # pas à la place d'un autre
        self.entrer(self.ana)
        self.assertContains(self.client.get(reverse("accueil")), "Je viens")
        self.repondre("oui")
        self.assertTrue(self.poste.confirme)
        self.assertEqual(self.repondre("non"), 404)  # déjà confirmé
        Poste.objects.update(confirme=False)
        self.repondre("non")
        self.assertIsNone(self.poste.personne)
        self.assertIn("ana Test ne peut pas venir (Organiste)", self.avis(self.responsable)[0])

    def test_changer_la_date_redemande_confirmation(self):
        self.mode("confirmer")
        self.affecter(self.ana)
        Poste.objects.filter(pk=self.poste.pk).update(confirme=True)
        self.modifier(self.office, titre="Fête")
        self.poste.refresh_from_db()
        self.assertTrue(self.poste.confirme)
        self.modifier(self.office, heure="11:00")
        self.poste.refresh_from_db()
        self.assertFalse(self.poste.confirme)
        self.assertEqual(self.avis(self.ana)[1:], [f"Office modifié : Fête, dimanche 7 mars 2100, {h}" for h in ("10:30", "11:00")])

    def test_page_sans_rapport_avec_le_nombre_de_postes(self):
        url = reverse("office", args=[self.office.pk])
        self.poste.affecter(self.ana)
        n = self.requetes(url)
        for i in range(4):
            self.poste.fonction.personnes.add(personne := self.compte(f"p{i}@exemple.org"))
            self.office.poste_set.create(fonction=self.poste.fonction, personne=personne if i % 2 else None)
        self.assertEqual(self.requetes(url), n)

    def test_volontariat(self):
        self.entrer(self.ana)
        self.assertEqual(self.proposer(), 404)  # mode non actif
        self.entrer(self.responsable)
        self.mode("volontariat")
        self.entrer(self.ana)
        self.assertContains(self.client.get(reverse("office", args=[self.office.pk])), "Me proposer")
        self.proposer()
        self.proposer()
        self.proposer("0")
        self.assertFalse(Candidature.objects.exists())
        self.proposer()
        self.assertIn("ana Test se propose (Organiste)", self.avis(self.responsable)[0])
        self.entrer(self.responsable)
        self.assertContains(self.client.get(reverse("office", args=[self.office.pk])), "Volontaires :")
        self.assertContains(self.client.get(reverse("office", args=[self.office.pk])), "ana Test")
        self.affecter(self.ana)
        self.assertTrue(self.poste.confirme)
        self.assertFalse(Candidature.objects.exists())
        self.entrer(self.ana)
        self.assertEqual(self.proposer(), 404)  # déjà affectée

    def test_pas_de_volontaire_sur_un_office_annule_ou_passe(self):
        self.mode("volontariat")
        self.entrer(self.ana)
        passe = make_aware(datetime(2020, 1, 1))
        for champs in ({"annule": True}, {"annule": False, "fin": passe}):
            Office.objects.update(**champs)
            self.assertEqual(self.proposer(), 404)

    def test_pas_deux_fois_la_meme_fonction(self):
        second = self.office.poste_set.create(fonction=self.poste.fonction)
        self.affecter(self.ana)
        self.affecter(self.ana, second)
        self.assertIsNone(second.personne)

    def test_accueil(self):
        Office.objects.all().delete()
        debut = now() + timedelta(hours=1)
        offices = [
            Office.objects.create(type=self.messe, debut=d, fin=d + timedelta(hours=1), publie=True)
            for d in (debut, debut + timedelta(days=1), debut + timedelta(days=40))
        ]
        self.mode("confirmer")
        for office in offices:
            Poste.objects.create(office=office, fonction=self.poste.fonction, personne=self.ana, confirme=office != offices[0])
        Poste.objects.create(office=offices[1], fonction=self.poste.fonction)
        Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(days=1))

        page = self.client.get(reverse("accueil")).context
        self.assertEqual((len(page["vacants"]), len(page["demandes"]), page["prochain"]), (1, 1, None))

        self.entrer(self.ana)
        page = self.client.get(reverse("accueil")).context
        [attendu] = page["attendus"]
        self.assertEqual((attendu.office, page["prochain"].office), (offices[0], offices[1]))
        self.assertEqual(sum(len(postes) for _j, _l, postes in page["semaine"]), 2)
        self.assertNotIn("vacants", page)
        self.assertNotIn("demandes", page)
        url = reverse("poste_repondre", args=[attendu.pk])
        self.assertRedirects(self.client.post(url, {"reponse": "oui", "next": reverse("accueil")}), reverse("accueil"))
        self.assertEqual(self.client.get(reverse("accueil")).context["prochain"].office, offices[0])

        self.ana.user_permissions.clear()  # sans droit sur le planning, l'accueil est le seul endroit où voir la suite
        self.assertEqual([p.office for p in self.client.get(reverse("accueil")).context["suivants"]], [offices[2]])

    def test_brouillon_puis_publication(self):
        Office.objects.all().delete()
        offices = self.creer("2100-03-07", repetition="semaine", jusqu_au="2100-03-21")
        for poste in Poste.objects.filter(fonction__nom="Organiste"):
            self.affecter(self.ana, poste)
        self.entrer(self.ana)
        self.assertNotContains(self.client.get(reverse("accueil")), "2100")
        self.entrer(self.responsable)
        self.assertEqual(self.avis(self.ana), [])
        self.client.post(reverse("publier"), {"from": "2100-03-01", "to": "2100-03-31", "nombre": 3})
        self.client.post(reverse("office_publier", args=[offices[0].pk]))
        self.assertEqual(self.avis(self.ana), ["Votre présence est prévue à 3 offices publiés."])
        self.client.post(reverse("office_annuler", args=[offices[0].pk]), {"annule": "1"})
        self.client.post(reverse("office_supprimer", args=[offices[1].pk]), {"portee": "suivants", "confirmer": "on"})
        self.assertEqual(
            self.avis(self.ana)[1:],
            ["Office annulé : Messe, dimanche 7 mars 2100, 10:30", "2 offices qui vous concernaient ont été supprimés."],
        )
        self.assertEqual(Office.objects.count(), 1)

    def test_rien_pour_un_office_passe_ni_pour_soi(self):
        self.affecter(self.responsable)
        Office.objects.update(debut=make_aware(datetime(2020, 1, 1)), fin=make_aware(datetime(2020, 1, 1, 1)))
        self.affecter(self.ana)
        self.assertFalse(Notification.objects.exists())

    def test_retirer_un_poste_retire_la_personne(self):
        self.affecter(self.ana)
        nom = f"besoin_{self.poste.fonction_id}"
        self.modifier(self.office, **{nom: 3})
        self.modifier(self.office, **{nom: 1})  # les postes vacants partent d'abord
        self.assertEqual(self.office.poste_set.get(fonction=self.poste.fonction).personne, self.ana)
        self.modifier(self.office, **{nom: 0})
        self.assertFalse(self.office.poste_set.filter(fonction=self.poste.fonction).exists())
        self.assertEqual(len(self.avis(self.ana)), 2)
        self.assertIn("n'est plus prévue", self.avis(self.ana)[1])

    def test_competences_incluses(self):
        paul = self.compte("paul@exemple.org")
        noms = ("Chantre principal / chef de chœur", "Chantre", "Organiste")
        chef, chantre, orgue = (Fonction.objects.get(nom=n) for n in noms)
        self.assertEqual(list(chef.inclut.all()), [chantre])  # livré ainsi
        self.client.post(reverse("competences", args=[paul.pk]), {"roles": [chef.pk]})
        self.assertEqual([list(f.competents(Utilisateur)) for f in (chef, chantre)], [[paul], [paul]])
        self.assertNotIn(paul, orgue.competents(Utilisateur))
        self.affecter(paul)
        self.assertIsNone(self.poste.personne)
        chantre.inclut.add(orgue, chef)  # de proche en proche, même en boucle
        self.affecter(paul)
        self.assertEqual(self.poste.personne, paul)
        chef.inclut.clear()
        chantre.inclut.clear()
        self.assertFalse(chantre.competents(Utilisateur).exists())

    def equipe(self, *choix, avant=None):
        postes = list(self.office.poste_set.all())
        avant = avant or [p.personne for p in postes]
        valeur = lambda u: f"u{u.pk}" if u else ""
        donnees = {f"poste{p.pk}-titulaire": valeur(u) for p, u in zip(postes, choix)}
        donnees |= {f"initial-poste{p.pk}-titulaire": valeur(u) for p, u in zip(postes, avant)}
        self.client.post(reverse("office_affecter", args=[self.office.pk]), donnees)
        return [p.personne for p in self.office.poste_set.all()]

    def test_toute_l_equipe_d_un_coup(self):
        bea = self.compte("bea@exemple.org")
        for fonction in Fonction.objects.all():
            fonction.personnes.add(self.ana, bea)
        self.assertEqual(self.equipe(self.ana, bea), [self.ana, bea])
        self.assertEqual((len(self.avis(self.ana)), len(self.avis(bea))), (1, 1))
        self.assertEqual(self.equipe(self.ana, None), [self.ana, None])  # seule Bea est prévenue
        self.assertEqual((len(self.avis(self.ana)), len(self.avis(bea))), (1, 2))
        self.assertEqual(self.equipe(None, self.ana), [None, self.ana])
        self.assertIn("Votre poste a changé", self.avis(self.ana)[-1])
        # Page périmée : un poste que l'on n'a pas touché garde ce qu'un autre y a mis.
        self.assertEqual(self.equipe(bea, None, avant=[None, None]), [bea, self.ana])
        page = self.client.get(reverse("office", args=[self.office.pk]))
        self.assertContains(page, f'data-fonction="{self.poste.fonction_id}"')
        self.entrer(self.ana)
        self.assertEqual(self.client.post(reverse("office_affecter", args=[self.office.pk])).status_code, 403)

    def test_rappels(self):
        Office.objects.all().delete()
        jour = now() + timedelta(days=2)
        offices = [
            Office.objects.create(type=self.messe, debut=jour, fin=jour + timedelta(hours=1), publie=p) for p in (True, False)
        ]
        offices[0].regler_besoins({self.poste.fonction: 2})
        poste = offices[0].poste_set.first()
        poste.personne = self.ana  # affectée, pas encore confirmée
        poste.save()
        Instance.objects.update(rappels_le=None)
        Notification.objects.all().delete()
        for _i in range(2):  # une seule fois, quel que soit le nombre de pages vues
            self.client.get(reverse("absences"))
        attendus = ["1 poste reste à pourvoir pour bientôt.", "1 office proche est encore en brouillon."]
        self.assertEqual(self.avis(self.responsable), attendus)
        self.assertEqual(len(self.avis(self.ana)), 1)
        Instance.objects.update(rappels_le=localtime().date() - timedelta(days=1))
        self.client.get(reverse("absences"))  # le lendemain, le même office n'est pas rappelé
        self.assertEqual(len(self.avis(self.ana)), 1)
        contexte = self.client.get(reverse("accueil")).context
        self.assertEqual((contexte["urgents"], contexte["brouillons"]), (1, [offices[1]]))
        Instance.objects.update(delai_vacants=1, delai_brouillons=0)
        contexte = self.client.get(reverse("accueil")).context
        self.assertEqual((contexte["urgents"], len(contexte["vacants"]), contexte["brouillons"]), (0, 1, []))
        Instance.objects.update(rappels_le=None, rappels=False, delai_vacants=7)
        self.client.get(reverse("absences"))
        self.assertEqual(self.avis(self.responsable), attendus)

    def test_une_tache_du_jour_en_echec_n_arrete_rien(self):
        def abimee():
            Notification.objects.create(destinataire=self.ana, texte="à annuler")
            raise ValueError

        Office.objects.update(debut=now() + timedelta(days=2), fin=now() + timedelta(days=2, hours=1))
        Notification.objects.all().delete()
        Instance.objects.update(rappels_le=None)
        with mock.patch("planning.rappels.recapituler", abimee), self.assertLogs("planning.rappels", "ERROR"):
            self.assertEqual(self.client.get(reverse("absences")).status_code, 200)
        self.assertEqual(Instance.objects.get().rappels_le, localtime().date())
        self.assertEqual(self.avis(self.ana), [])
        self.assertTrue(any("à pourvoir" in texte for texte in self.avis(self.responsable)))  # les tâches suivantes sont passées
        self.assertTrue(Journal.objects.filter(cible="recapituler", detail="ValueError").exists())

    def test_ecrire_a_une_competence(self):
        Utilisateur.objects.filter(pk=self.ana.pk).update(is_active=False)
        Exterieur.objects.create(nom="Passage", email="p+x@exemple.org").competences.add(self.poste.fonction)
        url = reverse("ecrire") + f"?roles={self.poste.fonction_id}"
        self.assertEqual(self.client.get(url).context["mailto"], "mailto:?to=p%2Bx@exemple.org,resp@exemple.org")
        Instance.objects.update(ecrire_champ="bcc", ecrire_copie="web@exemple.org")
        mailto = "mailto:?bcc=p%2Bx@exemple.org,resp@exemple.org&cc=web@exemple.org"
        self.assertEqual(self.client.get(url).context["mailto"], mailto)
        self.entrer(self.compte("sans@exemple.org"))
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_vider_l_equipe(self):
        url = reverse("office_vider", args=[self.office.pk])
        self.affecter(self.ana)
        self.client.post(url)  # sans confirmation
        self.poste.refresh_from_db()
        self.assertEqual(self.poste.personne, self.ana)
        self.client.post(url, {"confirmer": "on"})
        self.poste.refresh_from_db()
        self.assertIsNone(self.poste.personne)
        self.assertIn("n'est plus prévue", self.avis(self.ana)[-1])

    def test_apercu_de_la_publication(self):
        self.affecter(self.ana)
        Office.objects.update(publie=False)
        periode = {"from": "2100-03-01", "to": "2100-03-31"}
        contexte = self.client.get(reverse("publier"), periode).context
        self.assertEqual((contexte["offices"], contexte["prevenus"]), ([self.office], [self.ana]))
        self.assertIn(("al", "1 poste encore à pourvoir"), contexte["effets"])
        self.assertFalse(Office.objects.get().publie)  # l'aperçu n'agit pas
        self.client.post(reverse("publier"), periode | {"nombre": 2})
        self.assertFalse(Office.objects.get().publie)
        self.client.post(reverse("publier"), periode | {"nombre": 1})
        self.assertTrue(Office.objects.get().publie)

    def test_deux_postes_au_meme_office(self):
        for fonction in Fonction.objects.all():
            fonction.personnes.add(self.ana)
        self.assertEqual(self.equipe(self.ana, self.ana), [None, None])
        chef = self.office.poste_set.exclude(pk=self.poste.pk).get()
        self.affecter(self.ana, chef)
        self.affecter(self.ana)
        self.assertIsNone(self.poste.personne)
        Instance.objects.update(double_poste=True)
        self.affecter(self.ana)
        self.assertEqual(self.poste.personne, self.ana)
        self.equipe(None, None)
        self.assertEqual(self.equipe(self.ana, self.ana), [self.ana, self.ana])

    def test_transferer_une_competence(self):
        orgue, chantre = self.poste.fonction, Fonction.objects.get(nom="Chantre")
        chef = chantre.incluse_dans.get()
        self.messe.regler_besoins({chantre: 2})
        self.poste.affecter(self.ana)
        url = reverse("fonction_transferer", args=[orgue.pk])
        self.client.post(url, {"vers": chantre.pk, "supprimer": "on"})  # sans confirmation
        self.assertTrue(Fonction.objects.filter(pk=orgue.pk).exists())
        self.client.post(url, {"vers": chantre.pk, "supprimer": "on", "confirmer": "on"})
        self.assertFalse(Fonction.objects.filter(pk=orgue.pk).exists())
        self.poste.refresh_from_db()
        self.assertEqual((self.poste.personne, self.poste.fonction), (self.ana, chantre))
        self.assertIn(self.ana, chantre.personnes.all())
        self.assertEqual(self.messe.besoins(), {chef: 1, chantre: 3})
        self.client.post(reverse("fonction_transferer", args=[chantre.pk]), {"vers": chef.pk, "supprimer": "on", "confirmer": "on"})
        self.assertNotIn(chef, chef.inclut.all())

    def test_se_proposer_exige_la_competence(self):
        self.mode("volontariat")
        self.ana.competences.clear()
        self.entrer(self.ana)
        self.assertNotContains(self.client.get(reverse("office", args=[self.office.pk])), "Me proposer")
        self.assertEqual(self.proposer(), 404)

    def test_le_mode_se_regle_dans_l_administration(self):
        self.assertEqual(self.client.get(reverse("reglages")).status_code, 403)
        self.entrer(self.compte("admin@exemple.org", modele=TECHNIQUE))
        self.client.post(reverse("reglages_planning"), {"mode_affectation": "volontariat", "validite_liens": 90, "delai_vacants": 7, "delai_brouillons": 14, "delai_reponses": 0, "recap_jour": 0} | dict.fromkeys(LIMITES, 0))
        self.assertEqual(Instance.objects.get().mode_affectation, "volontariat")

    def test_personne_affectee_sans_droit_sur_le_planning(self):
        sans_droit = self.compte("x@exemple.org")
        self.poste.fonction.personnes.add(sans_droit)
        self.affecter(sans_droit)
        autre = Office.objects.create(type=self.messe, debut=self.office.debut, fin=self.office.fin, publie=True)
        self.entrer(sans_droit)
        self.assertEqual(self.client.get(reverse("office", args=[self.office.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("office", args=[autre.pk])).status_code, 404)

    def test_notifications_lues_et_privees(self):
        self.affecter(self.ana)
        self.assertNotContains(self.client.get(reverse("notifications")), "prévue")
        self.entrer(self.ana)
        self.assertContains(self.client.get(reverse("accueil")), '<b class="n al">1</b>')
        self.client.get(reverse("notifications"))  # les afficher ne les marque pas comme lues
        avis = self.ana.notification_set.get()
        self.assertFalse(avis.lue)
        self.assertRedirects(self.client.get(reverse("notification_ouvrir", args=[avis.pk])), reverse("office", args=[self.office.pk]))
        avis.refresh_from_db()
        self.assertTrue(avis.lue)

    def test_responsable_dont_le_droit_est_retire(self):
        self.responsable.user_permissions.remove(Permission.objects.get(codename="affecter"))
        self.assertNotIn(self.responsable, titulaires("planning.affecter"))


class FonctionsDesModelesTests(AffectationBase):
    def chantre(self):
        return Fonction.objects.get(nom="Chantre")

    def test_les_modeles_de_depart_portent_leur_fonction(self):
        self.assertEqual([f.nom for f in Group.objects.get(name="Chantre").fonctions.all()], ["Chantre"])

    def test_attribuer_puis_retirer_un_modele(self):
        paul = self.compte("paul@exemple.org", modele="Chantre")
        self.assertEqual(list(paul.competences.all()), [self.chantre()])
        paul.groups.clear()
        self.assertFalse(paul.competences.exists())

    def test_fonction_cochee_a_la_main_conservee(self):
        paul = self.compte("paul@exemple.org")
        paul.competences.add(self.chantre())
        paul.groups.add(Group.objects.get(name="Chantre"))
        paul.groups.clear()
        self.assertEqual(list(paul.competences.all()), [self.chantre()])

    def test_fonction_portee_par_deux_modeles(self):
        autre = Group.objects.create(name="Autre")
        autre.fonctions.add(self.chantre())
        paul = self.compte("paul@exemple.org", modele="Chantre")
        paul.groups.add(autre)
        paul.groups.remove(Group.objects.get(name="Chantre"))
        self.assertEqual(list(paul.competences.all()), [self.chantre()])
        paul.groups.remove(autre)
        self.assertFalse(paul.competences.exists())

    def test_decocher_a_la_main_n_est_pas_defait_par_le_modele(self):
        paul = self.compte("paul@exemple.org", modele="Chantre")
        self.client.post(reverse("competences", args=[paul.pk]), {"x": "1"})  # un POST vide serait pris pour un affichage
        self.assertFalse(paul.competences.exists())
        paul.groups.clear()
        paul.groups.add(Group.objects.get(name="Chantre"))
        self.assertEqual(list(paul.competences.all()), [self.chantre()])  # nouvelle attribution : redonnée

    def test_un_compte_avec_le_modele_peut_se_proposer(self):
        self.mode("volontariat")
        paul = self.compte("paul@exemple.org", modele="Organiste")  # sans cocher la fonction à la main
        self.entrer(paul)
        self.assertContains(self.client.get(reverse("office", args=[self.office.pk])), "Me proposer")

    def test_droit_sans_fonction_expliquee(self):
        self.mode("volontariat")
        paul = self.compte("paul@exemple.org", modele="Organiste")
        paul.competences.clear()
        self.entrer(paul)
        page = self.client.get(reverse("office", args=[self.office.pk]))
        self.assertNotContains(page, "Me proposer")
        self.assertContains(page, "mais pas cette fonction")

    def modele(self, donnees, *droits):
        chantre = Group.objects.get(name="Chantre")
        self.entrer(self.compte("gest@exemple.org", "gerer_modeles", *droits))
        return chantre, self.client.post(reverse("modele_modifier", args=[chantre.pk]), {"name": "Chantre"} | donnees)

    def test_modifier_un_modele_demande_de_l_appliquer(self):
        paul = self.compte("paul@exemple.org", modele="Chantre")
        organiste = Fonction.objects.get(nom="Organiste")
        chantre, reponse = self.modele({"fonctions": [self.chantre().pk, organiste.pk]})
        self.assertContains(reponse, "Appliquer ce modèle à 1 utilisateur")
        self.assertContains(reponse, "paul Test")
        self.assertEqual(chantre.fonctions.count(), 1)  # rien d'enregistré encore
        self.assertEqual(paul.competences.count(), 1)

    def test_appliquer_aux_utilisateurs(self):
        paul = self.compte("paul@exemple.org", modele="Chantre")
        organiste = Fonction.objects.get(nom="Organiste")
        chantre, reponse = self.modele({"fonctions": [self.chantre().pk, organiste.pk], "appliquer": "1", "comptes": [paul.pk]}, "voir_planning", "se_proposer", "voir_partitions")  # l'acteur a les droits du modèle
        self.assertRedirects(reponse, reverse("modeles"))
        self.assertEqual(chantre.fonctions.count(), 2)
        self.assertEqual(set(paul.competences.all()), {self.chantre(), organiste})

    def test_appliquer_sans_les_droits_du_modele_ignore_le_compte(self):
        paul = self.compte("paul@exemple.org", modele="Chantre")
        organiste = Fonction.objects.get(nom="Organiste")
        self.modele({"fonctions": [self.chantre().pk, organiste.pk], "appliquer": "1", "comptes": [paul.pk]})
        self.assertEqual(list(paul.competences.all()), [self.chantre()])

    def test_enregistrer_sans_appliquer(self):
        paul = self.compte("paul@exemple.org", modele="Chantre")
        organiste = Fonction.objects.get(nom="Organiste")
        chantre, _reponse = self.modele({"fonctions": [self.chantre().pk, organiste.pk], "appliquer": "0"})
        self.assertEqual(chantre.fonctions.count(), 2)
        self.assertEqual(list(paul.competences.all()), [self.chantre()])

    def test_choisir_un_modele_dans_les_droits_d_un_compte(self):
        paul = self.compte("paul@exemple.org")
        paul.groups.set([Group.objects.get(name="Organiste")])
        self.assertEqual([f.nom for f in paul.competences.all()], ["Organiste"])


class PropositionsTests(AffectationBase):
    def setUp(self):
        super().setUp()
        self.mode("volontariat")
        self.entrer(self.ana)
        self.proposer()
        self.entrer(self.responsable)
        self.candidature = Candidature.objects.get()

    def traiter(self, reponse):
        url = reverse("candidature_traiter", args=[self.candidature.pk])
        return self.client.post(url, {"reponse": reponse})

    def test_requetes_sans_rapport_avec_le_nombre_d_offices(self):
        exterieur = Exterieur.objects.create(nom="Passage")
        exterieur.competences.add(self.poste.fonction)
        Instance.objects.update(exterieurs_se_proposent=True)

        def mesurer():
            with CaptureQueriesContext(connection) as requetes:
                ouverts = ouverts_exterieur(exterieur)
            self.entrer(self.ana)
            accueil = self.requetes(reverse("accueil"))
            self.entrer(self.responsable)
            return accueil, len(requetes), len(ouverts)

        self.creer("2100-04-04")
        Office.objects.update(publie=True)
        accueil, acces, ouverts = mesurer()
        self.creer("2100-04-11", repetition="semaine", jusqu_au="2100-05-30")
        Office.objects.update(publie=True)
        self.assertEqual(mesurer(), (accueil, acces, ouverts + 8))

    def test_fonction_incluse_de_proche_en_proche(self):
        a, b = (Fonction.objects.create(nom=nom) for nom in ("Incluante", "Entre-deux"))
        a.inclut.add(b)
        b.inclut.add(self.poste.fonction)
        bob = self.compte("bob@exemple.org", "se_proposer")
        poste = Poste.objects.get(pk=self.poste.pk)
        self.assertFalse(peut_postuler(bob, poste))
        a.personnes.add(bob)
        self.assertTrue(peut_postuler(bob, poste))

    def test_accepter_affecte_et_previent(self):
        self.assertRedirects(self.traiter("oui"), reverse("office", args=[self.office.pk]))
        self.poste.refresh_from_db()
        self.assertEqual((self.poste.personne, self.poste.confirme), (self.ana, True))
        self.assertFalse(Candidature.objects.exists())
        self.assertEqual(len(self.avis(self.ana)), 1)
        self.assertIn("Votre présence est prévue", self.avis(self.ana)[0])

    def test_refuser_ne_previent_pas(self):
        self.traiter("non")
        self.poste.refresh_from_db()
        self.assertIsNone(self.poste.personne)
        self.assertFalse(Candidature.objects.exists())
        self.assertEqual(self.avis(self.ana), [])

    def test_accepter_refuse_si_la_personne_n_est_plus_disponible(self):
        Absence.objects.create(personne=self.ana, debut=self.office.debut, fin=self.office.fin, etat=Absence.Etat.VALIDEE)
        self.traiter("oui")
        self.poste.refresh_from_db()
        self.assertIsNone(self.poste.personne)
        self.assertTrue(Candidature.objects.exists())

    def test_sans_droit_d_affecter(self):
        self.entrer(self.ana)
        self.assertEqual(self.traiter("oui").status_code, 403)
        self.assertTrue(Candidature.objects.exists())

    def test_boutons_et_carte_de_l_accueil(self):
        page = self.client.get(reverse("office", args=[self.office.pk]))
        self.assertContains(page, "Accepter")
        self.assertContains(page, "Refuser")
        accueil = self.client.get(reverse("accueil"))
        self.assertContains(accueil, "Propositions en attente")
        self.assertEqual(len(accueil.context["propositions"]), 1)
        self.entrer(self.ana)
        self.assertNotContains(self.client.get(reverse("accueil")), "Propositions en attente")

    def test_carte_absente_sans_proposition(self):
        self.traiter("non")
        self.assertNotContains(self.client.get(reverse("accueil")), "Propositions en attente")

    def test_changer_de_mode_avec_des_demandes(self):
        for autre in ("office", "confirmer"):
            self.mode(autre)
            self.entrer(self.ana)
            self.assertNotContains(self.client.get(reverse("office", args=[self.office.pk])), "Me proposer")
            self.assertEqual(self.proposer(), 404)  # plus de nouvelle demande
            self.assertTrue(Candidature.objects.exists())  # mais l'existante reste
            self.mode("volontariat")
            self.assertContains(self.client.get(reverse("office", args=[self.office.pk])), "Me retirer")

    def test_se_retirer_apres_changement_de_mode(self):
        self.mode("office")
        self.entrer(self.ana)
        self.proposer("0")
        self.assertFalse(Candidature.objects.exists())

    def test_affecter_un_volontaire_hors_volontariat_le_confirme(self):
        self.mode("office")
        self.affecter(self.ana)
        self.assertTrue(self.poste.confirme)
        self.assertFalse(Candidature.objects.exists())

    def test_affecter_un_autre_garde_la_demande(self):
        autre = self.compte("autre@exemple.org", modele="Organiste")
        self.mode("confirmer")
        self.affecter(autre)
        self.assertFalse(self.poste.confirme)
        self.assertEqual(Candidature.objects.get().personne, self.ana)


class AbsenceTests(AffectationBase):
    def demander(self, du="2100-03-07", **champs):
        self.entrer(self.ana)
        reponse = self.client.post(reverse("absence_creer"), {"du": du} | champs)
        self.entrer(self.responsable)
        return Absence.objects.latest("pk") if reponse.status_code == 302 else None

    def traiter(self, absence, reponse="oui"):
        return self.client.post(reverse("absence_traiter", args=[absence.pk]), {"reponse": reponse}).status_code

    def test_periodes(self):
        for champs, attendu in (
            ({}, "le 7 mars 2100"),
            ({"au": "2100-03-09"}, "du 7 mars 2100 au 9 mars 2100"),
            ({"heure_debut": "18:00"}, "du 7 mars 2100, 18:00 au 8 mars 2100, 00:00"),
            ({"heure_debut": "08:00", "heure_fin": "10:00"}, "du 7 mars 2100, 08:00 au 7 mars 2100, 10:00"),
        ):
            with self.subTest(attendu):
                Absence.objects.all().delete()
                self.assertEqual(str(self.demander(**champs)), attendu)
        for champs in ({"au": "2100-03-06"}, {"heure_debut": "10:00", "heure_fin": "10:00"}, {"heure_fin": "00:00"}):
            with self.subTest(champs):
                self.assertIsNone(self.demander(**champs))

    def test_valider_retire_des_offices_de_la_periode(self):
        [autre] = [o for o in self.creer("2100-03-08") if o != self.office]
        second = autre.poste_set.get(fonction=self.poste.fonction)
        self.affecter(self.ana)
        self.affecter(self.ana, second)
        absence = self.demander()
        self.assertIn("ana Test demande une absence le 7 mars 2100.", self.avis(self.responsable))
        self.assertContains(self.client.get(reverse("absences")), "sera retirée de")
        self.traiter(absence)
        self.poste.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((self.poste.personne, second.personne), (None, self.ana))
        self.assertEqual(
            self.avis(self.ana)[-1],
            "Votre absence le 7 mars 2100 est validée. Votre présence n'est plus prévue à 1 office.",
        )
        self.assertEqual(self.traiter(absence, "non"), 404)  # déjà traitée

    def test_refuser(self):
        self.affecter(self.ana)
        self.traiter(self.demander(), "non")
        self.poste.refresh_from_db()
        self.assertEqual(self.poste.personne, self.ana)
        self.assertEqual(Absence.objects.get().etat, Absence.Etat.REFUSEE)
        self.assertNotContains(self.client.get(reverse("office", args=[self.office.pk])), "– absence")

    def test_alertes(self):
        page = reverse("office", args=[self.office.pk])
        self.demander(heure_debut="11:30")  # commence quand l'office finit
        self.assertNotContains(self.client.get(page), "absence demandée")
        absence = self.demander(heure_debut="11:00")
        self.assertContains(self.client.get(page), "ana Test – absence demandée")
        self.affecter(self.ana)  # possible, mais signalé
        self.assertEqual(self.poste.personne, self.ana)
        self.assertContains(self.client.get(page), "Attention : absence demandée")
        self.traiter(absence)
        self.affecter(self.ana)
        self.assertIsNone(self.poste.personne)
        self.assertContains(self.client.get(page), "Indisponibles : ana Test (absence validée)")
        self.entrer(self.compte("c@exemple.org", modele="Chantre"))
        self.assertNotContains(self.client.get(reverse("office", args=[self.office.pk])), "absence validée")

    def test_confidentialite(self):
        absence = self.demander(motif="Rendez-vous")
        self.traiter(absence)
        self.assertContains(self.client.get(reverse("absences")), "Rendez-vous")
        self.entrer(self.compte("c@exemple.org", modele="Chantre"))
        self.assertNotContains(self.client.get(reverse("absences")), "Rendez-vous")
        self.assertEqual(self.client.post(reverse("absence_supprimer", args=[absence.pk])).status_code, 404)

    def test_renoncer(self):
        absence = self.demander()
        self.traiter(absence)
        self.entrer(self.ana)
        self.client.post(reverse("absence_supprimer", args=[absence.pk]))
        self.assertFalse(Absence.objects.exists())
        self.assertEqual(self.avis(self.responsable)[-1], "ana Test renonce à son absence le 7 mars 2100.")

    def test_saisie_par_un_responsable(self):
        champs = {"personne": self.ana.pk, "du": "2100-03-07"}
        self.client.post(reverse("absence_creer"), champs)
        absence = Absence.objects.get()
        self.assertEqual((absence.personne, absence.etat), (self.ana, Absence.Etat.DEMANDEE))
        self.traiter(absence)
        self.client.post(reverse("absence_supprimer", args=[absence.pk]))
        self.assertFalse(Absence.objects.exists())
        self.assertEqual(self.avis(self.ana)[-1], "Votre absence le 7 mars 2100 a été supprimée.")
        autre = self.entrer(self.compte("c@exemple.org", modele="Chantre"))
        self.client.post(reverse("absence_creer"), champs)  # sans le droit : toujours pour soi
        self.assertEqual(Absence.objects.get().personne, autre)


class BlocageTests(AffectationBase):
    """Une personne confirmée ailleurs ou en absence validée ne peut pas être affectée."""

    def setUp(self):
        super().setUp()
        self.autre = self.office_a("2100-03-07", "11:00")
        self.second = self.autre.poste_set.get(fonction=self.poste.fonction)

    def office_a(self, jour, heure):
        self.creer(jour, heure)
        Office.objects.update(publie=True)
        return Office.objects.latest("pk")

    def absente(self, du):
        debut = make_aware(datetime.fromisoformat(du))
        Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(days=1), etat="validee")

    def refuse(self, office, **champs):
        url = reverse("office_modifier", args=[office.pk])
        form = self.client.get(url).context["form"]
        donnees = {c.name: c.value() for c in form if c.value() is not None} | champs
        self.assertContains(self.client.post(url, donnees), "Retirez d&#x27;abord cette personne")
        avant = office.debut
        office.refresh_from_db()
        self.assertEqual(office.debut, avant)

    def test_planning_des_absences(self):
        self.absente("2100-03-30")
        debut = make_aware(datetime(2100, 3, 31, 12))
        for etat in ("demandee", "refusee"):
            Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(days=2), etat=etat)
        page = self.client.get(reverse("absences_planning"), {"date": "2100-03-15"})
        [(personne, cases)] = page.context["lignes"]
        vues = {j.day: (c["absence"].etat, c["partielle"]) for j, c in cases if c}
        self.assertEqual((personne, vues), (self.ana, {30: ("validee", False), 31: ("demandee", True)}))
        self.entrer(self.ana)
        self.assertEqual(self.client.get(reverse("absences_planning")).status_code, 403)

    def test_confirmee_ailleurs(self):
        self.affecter(self.ana)
        self.affecter(self.ana, self.second)
        self.assertIsNone(self.second.personne)
        self.assertContains(self.client.get(reverse("office", args=[self.autre.pk])), "ana Test (déjà pris : Messe 10:30)")
        self.client.post(reverse("office_annuler", args=[self.office.pk]), {"annule": "1"})
        self.affecter(self.ana, self.second)
        self.assertEqual(self.second.personne, self.ana)
        self.client.post(reverse("office_annuler", args=[self.office.pk]), {"annule": "0"})
        self.office.refresh_from_db()
        self.assertTrue(self.office.annule)  # le rétablir créerait un doublon

    def test_un_seul_des_deux_peut_etre_confirme(self):
        self.mode("confirmer")
        self.affecter(self.ana)
        self.affecter(self.ana, self.second)
        self.assertEqual(self.second.personne, self.ana)
        self.entrer(self.ana)
        self.repondre("oui")
        self.assertTrue(self.poste.confirme)
        self.client.post(reverse("poste_repondre", args=[self.second.pk]), {"reponse": "oui"})
        self.second.refresh_from_db()
        self.assertFalse(self.second.confirme)

    def test_exterieur(self):
        passage = Exterieur.objects.create(nom="De passage")
        passage.competences.add(self.poste.fonction)
        self.affecter(passage)
        self.affecter(passage, self.second)
        self.assertIsNone(self.second.titulaire)

    def test_deplacer(self):
        self.affecter(self.ana)
        loin = self.office_a("2100-03-08", "10:30")
        self.affecter(self.ana, loin.poste_set.get(fonction=self.poste.fonction))
        self.refuse(loin, date="2100-03-07")
        self.absente("2100-03-09")
        self.refuse(loin, date="2100-03-09")
        self.modifier(loin, date="2100-03-10")

    def test_decaler_une_serie_ne_se_gene_pas_elle_meme(self):
        Office.objects.all().delete()
        offices = self.creer("2100-03-07", repetition="jour", jusqu_au="2100-03-09")
        for office in offices:
            self.affecter(self.ana, office.poste_set.get(fonction=self.poste.fonction))
        self.modifier(offices[0], date="2100-03-08", suivants="on")
        self.assertEqual(jours(Office.objects.all()), ["2100-03-08", "2100-03-09", "2100-03-10"])

    def test_volontaire_absent(self):
        self.mode("volontariat")
        self.absente("2100-03-07")
        self.entrer(self.ana)
        self.assertNotContains(self.client.get(reverse("office", args=[self.office.pk])), "Me proposer")
        self.assertEqual(self.proposer(), 404)


class PasseTests(PlanningBase):
    """Ce qui est passé ne se supprime plus ; le corriger laisse une trace."""

    def setUp(self):
        super().setUp()
        self.ana = self.compte("ana@exemple.org", modele="Organiste")
        self.passe, self.futur = (self.creer_le(now() + timedelta(days=n)) for n in (-3, 3))

    def creer_le(self, debut):
        office = Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1), publie=True)
        Poste.objects.create(office=office, fonction=Fonction.objects.get(nom="Organiste"), personne=self.ana)
        return office

    def test_office(self):
        self.client.post(reverse("office_supprimer", args=[self.passe.pk]))
        self.client.post(reverse("office_vider", args=[self.passe.pk]), {"confirmer": "on"})
        self.assertEqual(self.passe.poste_set.get().personne, self.ana)
        page = self.client.get(reverse("office", args=[self.passe.pk]))
        self.assertNotContains(page, reverse("office_supprimer", args=[self.passe.pk]))
        self.client.post(reverse("office_supprimer", args=[self.futur.pk]))
        self.assertEqual(list(Office.objects.all()), [self.passe])

    def test_suppression_par_periode(self):
        jours = {"from": localtime(now()).date() - timedelta(days=9), "to": localtime(now()).date() + timedelta(days=9)}
        donnees = {"type": self.messe.pk, "confirmer": "on", "nombre": 1} | jours
        self.client.post(reverse("offices_supprimer"), donnees)
        self.assertEqual(list(Office.objects.all()), [self.passe])

    def test_serie(self):
        Office.objects.update(serie="12345678-1234-5678-1234-567812345678")
        self.client.post(reverse("office_supprimer", args=[self.futur.pk]), {"portee": "tous", "confirmer": "on"})
        self.assertEqual(list(Office.objects.all()), [self.passe])

    def test_corriger_est_inscrit_avec_l_ancienne_valeur(self):
        poste = self.passe.poste_set.get()
        self.client.post(reverse("poste_affecter", args=[poste.pk]), {"titulaire": ""})
        ligne = Journal.objects.get(niveau=Journal.Niveau.WARNING)
        self.assertEqual(ligne.action, "Correction après coup : poste")
        self.assertIn("personne : ana Test → –", ligne.detail)

    def test_se_retirer_apres_coup(self):
        Poste.objects.update(confirme=False)
        self.entrer(self.ana)
        for office, code in ((self.passe, 404), (self.futur, 302)):
            reponse = self.client.post(reverse("poste_repondre", args=[office.poste_set.get().pk]), {"reponse": "non"})
            self.assertEqual(reponse.status_code, code)
        self.assertEqual(self.passe.poste_set.get().personne, self.ana)

    def test_absence(self):
        self.entrer(self.ana)
        for jours in (-3, 3):
            debut = now() + timedelta(days=jours)
            absence = Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(hours=1))
            self.client.post(reverse("absence_supprimer", args=[absence.pk]))
            self.assertEqual(Absence.objects.filter(pk=absence.pk).exists(), jours < 0)


class ChargeTests(PlanningBase):
    """Mars 2100 commence un lundi ; le 7 est un dimanche."""

    def setUp(self):
        super().setUp()
        self.ana = self.compte("ana@exemple.org", modele="Organiste")
        self.organiste = Fonction.objects.get(nom="Organiste")
        self.organiste.personnes.add(self.ana)
        self.regler(repos_heures=0)

    def regler(self, **limites):
        Instance.objects.update(**limites)

    def service(self, jour, heure, titulaire=None, **champs):
        debut = make_aware(datetime(2100, 3, jour, heure))
        office = Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1), **champs)
        poste = Poste.objects.create(office=office, fonction=self.organiste)
        if titulaire:
            poste.affecter(titulaire)
        return office

    def charge(self, office, titulaire=None):
        return depassements([office], tous=True).get(office.pk, {}).get(titulaire or self.ana, [])

    def test_repos_entre_deux_jours(self):
        self.regler(repos_heures=11)
        soir = self.service(8, 21, self.ana)  # finit à 22 h
        texte = "10 h de repos entre le 8 mars et le 9 mars (minimum 11 h)"
        self.assertEqual(self.charge(self.service(9, 8)), [texte])
        self.assertEqual(self.charge(self.service(9, 9)), [])  # 11 h tout juste
        self.service(9, 8, self.ana)
        self.assertEqual(self.charge(soir), [texte])  # vu aussi depuis la veille
        self.assertEqual(self.charge(self.service(8, 12)), [])  # pas le dernier service du jour

    def test_services_par_jour(self):
        self.regler(services_jour=2)
        self.service(8, 8, self.ana)
        dernier = self.service(8, 18)
        self.assertEqual(self.charge(dernier), [])
        self.service(8, 12, self.ana)
        self.assertEqual(self.charge(dernier), ["3 services le 8 mars (maximum 2)"])
        self.assertEqual(self.charge(self.service(9, 8)), [])

    def test_semaine_de_l_instance(self):
        self.regler(services_semaine=1, debut_semaine=0)
        self.service(8, 8, self.ana)
        dimanche = self.service(7, 8)
        self.assertEqual(self.charge(dimanche), [])
        self.assertEqual(self.charge(self.service(14, 8)), ["2 services la semaine du 8 mars (maximum 1)"])
        self.regler(debut_semaine=6)
        self.assertEqual(self.charge(dimanche), ["2 services la semaine du 7 mars (maximum 1)"])

    def test_jours_de_repos(self):
        self.regler(jours_repos=1)
        for jour in range(8, 14):
            self.service(jour, 8, self.ana)
        self.assertEqual(self.charge(self.service(13, 18)), [])
        self.assertEqual(self.charge(self.service(14, 8)), ["aucun jour de repos la semaine du 8 mars (minimum 1)"])

    def test_zero_et_offices_annules_ne_comptent_pas(self):
        self.service(8, 8, self.ana)
        office = self.service(8, 18)
        self.assertEqual(self.charge(office), [])
        self.regler(services_jour=1)
        self.assertTrue(self.charge(office))
        Office.objects.exclude(pk=office.pk).update(annule=True)
        self.assertEqual(self.charge(office), [])

    def test_deux_postes_au_meme_office_font_un_service(self):
        self.regler(services_jour=1)
        office = self.service(8, 8, self.ana)
        Poste.objects.create(office=office, fonction=self.organiste, personne=self.ana)
        self.assertEqual(self.charge(office), [])

    def test_exception_d_une_personne(self):
        self.regler(services_jour=1)
        self.service(8, 8, self.ana)
        office = self.service(8, 18)
        Utilisateur.objects.filter(pk=self.ana.pk).update(services_jour=2)
        self.assertTrue(self.charge(office))  # exceptions non permises par l'instance
        self.regler(charge_exceptions=True)
        self.assertEqual(self.charge(office), [])
        Utilisateur.objects.filter(pk=self.ana.pk).update(services_jour=0)  # aucune limite
        self.assertEqual(self.charge(office), [])

    def test_exterieur(self):
        self.regler(charge_exceptions=True)
        luc = Exterieur.objects.create(nom="Luc", services_jour=1)
        self.service(8, 8, luc)
        self.assertEqual(self.charge(self.service(8, 18), luc), ["2 services le 8 mars (maximum 1)"])

    def test_avertit_sans_bloquer(self):
        self.regler(services_jour=1)
        self.service(8, 8, self.ana)
        office = self.service(8, 18)
        poste, texte = office.poste_set.get(), "2 services le 8 mars (maximum 1)"
        page = reverse("office", args=[office.pk])
        self.assertContains(self.client.get(page), f"ana Test – {texte}")
        adresse = reverse("poste_affecter", args=[poste.pk])
        self.assertContains(self.client.get(adresse), f"ana Test – {texte}")
        self.client.post(adresse, {"titulaire": f"u{self.ana.pk}"})
        poste.refresh_from_db()
        self.assertEqual(poste.personne, self.ana)
        self.assertContains(self.client.get(page), f"Attention : {texte}")

    def test_planning_seulement_pour_qui_affecte(self):
        self.regler(services_jour=1)
        for heure in (8, 18):
            self.service(8, heure, self.ana, publie=True)
        for vue in ("month", "week"):
            self.entrer(Utilisateur.objects.get(email="maitre@exemple.org"))
            adresse = reverse("planning") + f"?view={vue}&date=2100-03-08"
            self.assertContains(self.client.get(adresse), "2 services le 8 mars (maximum 1)")
            self.assertContains(self.client.get(adresse), "1 avertissement de charge")
            self.entrer(self.ana)
            self.assertNotContains(self.client.get(adresse), "maximum 1")

    def test_recapitulatif_avant_de_publier(self):
        self.regler(services_jour=1)
        for heure in (8, 18):
            self.service(8, heure, self.ana)
        periode = {"from": "2100-03-01", "to": "2100-03-31"}
        reponse = self.client.get(reverse("publier"), periode)
        self.assertEqual(reponse.context["charge"], [(self.ana, ["2 services le 8 mars (maximum 1)"])])
        self.assertContains(reponse, "2 services le 8 mars (maximum 1)", count=1)
        self.client.post(reverse("publier"), periode | {"nombre": 2})
        self.assertEqual(Office.objects.filter(publie=True).count(), 2)

    def test_reglages_et_fiches(self):
        droits_requis = ("modifier_utilisateur", "gerer_exterieurs", "regler_planning")
        self.entrer(self.compte("admin@exemple.org", *droits_requis))
        fiches = [reverse("utilisateur_modifier", args=[self.compte("luc@exemple.org").pk]), reverse("exterieur_creer")]
        for permis in (False, True):
            self.regler(charge_exceptions=permis)
            for adresse in fiches:
                self.assertEqual("repos_heures" in self.client.get(adresse).context["form"].fields, permis)


class LotF4Tests(PlanningBase):
    def test_repetition_personnalisee(self):
        attendus = (
            ({"intervalle": 3, "unite": "jour", "occurrences": 3}, ["2027-03-07", "2027-03-10", "2027-03-13"]),
            (  # lundis et mercredis, une semaine sur deux, à partir de la semaine d'un dimanche
                {"intervalle": 2, "unite": "semaine", "jours_semaine": ["0", "2"], "occurrences": 4},
                ["2027-03-15", "2027-03-17", "2027-03-29", "2027-03-31"],
            ),
            ({"intervalle": 2, "unite": "mois", "mensuel": "rang", "jusqu_au": "2027-08-01"}, ["2027-03-07", "2027-05-02", "2027-07-04"]),
            ({"unite": "mois", "mensuel": "date", "occurrences": 2}, ["2027-03-07", "2027-04-07"]),
            ({"unite": "mois", "mensuel": "dernier", "jusqu_au": "2027-05-31"}, ["2027-03-28", "2027-04-25", "2027-05-30"]),
        )
        for champs, dates in attendus:
            with self.subTest(champs):
                Office.objects.all().delete()
                offices = self.creer(repetition="personnalisee", **champs)
                self.assertEqual(jours(offices), dates)
        self.assertEqual(len({o.serie for o in offices}), 1)

    def test_nombre_d_occurrences_avec_une_repetition_ordinaire(self):
        self.assertEqual(jours(self.creer(repetition="semaine", occurrences=2)), ["2027-03-07", "2027-03-14"])

    def test_chaque_mois(self):
        offices = self.creer(repetition="mois", mensuel="rang", intervalle=2, jusqu_au="2027-08-01")
        self.assertEqual(jours(offices), ["2027-03-07", "2027-05-02", "2027-07-04"])

    def test_jours_saints_decoches_par_defaut(self):
        TypeOffice.objects.filter(pk=self.messe.pk).update(office_aelf="messes")
        serie = {"repetition": "personnalisee", "jours_semaine": ["3", "4", "5"], "jusqu_au": "2027-03-27"}
        self.assertEqual(jours(self.creer("2027-03-25", **serie)), ["2027-03-25"])
        Office.objects.all().delete()
        offices = self.creer("2027-03-25", saints=["2027-03-27"], **serie)
        self.assertEqual(jours(offices), ["2027-03-25", "2027-03-27"])

    def test_apercu_sans_rien_creer(self):
        TypeOffice.objects.filter(pk=self.messe.pk).update(office_aelf="messes")
        donnees = {"type": self.messe.pk, "date": "2027-03-25", "heure": "10:30", "repetition": "personnalisee", "jours_semaine": ["3", "4"], "jusqu_au": "2027-04-02"}
        reponse = self.client.post(reverse("office_apercu"), donnees)
        self.assertContains(reponse, "3 offices seront créés.")
        self.assertContains(reponse, 'value="2027-03-26"')
        self.assertFalse(Office.objects.exists())

    def test_sans_fin_un_an_apres_la_date(self):
        offices = self.creer(repetition="personnalisee", unite="jour")
        self.assertEqual((min(jours(offices)), max(jours(offices)), len(offices)), ("2027-03-07", "2028-03-07", 365))  # 367 jours moins deux jours saints sans messe
        Office.objects.all().delete()
        self.assertEqual(jours(self.creer()), ["2027-03-07"])  # sans répétition : un seul office
        Office.objects.all().delete()
        self.assertEqual(self.creer(repetition="personnalisee", unite="jour", jusqu_au="2028-03-08"), [])  # plus d'un an

    def test_besoins_et_programme_choisis_a_la_creation(self):
        from repertoire.models import Moment, Programme

        entree, envoi = Moment.objects.get(nom="Entrée"), Moment.objects.get(nom="Envoi")
        organiste = Fonction.objects.get(nom="Organiste")
        offices = self.creer(repetition="semaine", occurrences=2, **{f"besoin_{organiste.pk}": 3}, moments=[entree.pk, envoi.pk])
        for office in offices:
            self.assertEqual(office.besoins()[organiste], 3)
            self.assertEqual([x.moment for x in office.programme.ligne_set.all()], [entree, envoi])
        self.assertEqual(self.messe.besoins()[organiste], 1)
        Office.objects.all().delete()
        [office] = self.creer()  # sans choix : le type, et pas de programme avant l'ouverture
        self.assertEqual(office.besoins()[organiste], 1)
        self.assertFalse(Programme.objects.exists())

    def test_valeurs_du_type_en_indicatif(self):
        defauts = self.client.get(reverse("office_creer")).context["form"].defauts()
        self.assertEqual(defauts[self.messe.pk]["aides"]["duree"], "Si vide : celui du type (60)")
        self.assertContains(self.client.get(reverse("office_creer")), "/creation.")

    def test_suppression_de_plusieurs_types(self):
        autre = TypeOffice.objects.get(nom="Vêpres")
        futur = now() + timedelta(days=3)
        for type_office in (self.messe, autre, TypeOffice.objects.get(nom="Messe internationale")):
            Office.objects.create(type=type_office, debut=futur, fin=futur + timedelta(hours=1), publie=True)
        jours = {"from": localtime(now()).date(), "to": localtime(now()).date() + timedelta(days=9)}
        page = self.client.get(reverse("offices_supprimer"), {"type": [self.messe.pk, autre.pk]} | jours)
        self.assertEqual(len(page.context["offices"]), 2)
        self.client.post(reverse("offices_supprimer"), {"type": [self.messe.pk, autre.pk], "confirmer": "on", "nombre": 2} | jours)
        self.assertEqual(Office.objects.get().type.nom, "Messe internationale")

    def test_confirmation_avant_de_toucher_au_passe(self):
        debut = now() - timedelta(days=3)
        passe = Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1), publie=True)
        futur = Office.objects.create(type=self.messe, debut=now() + timedelta(days=3), fin=now() + timedelta(days=3, hours=1), publie=True)
        for adresse, texte in ((reverse("office_modifier", args=[passe.pk]), True), (reverse("office_modifier", args=[futur.pk]), False)):
            self.assertEqual("quelque chose de passé" in self.client.get(adresse).content.decode(), texte)
        Instance.objects.update(sans_confirmation=["modifier_passe"])
        self.assertNotContains(self.client.get(reverse("office_modifier", args=[passe.pk])), "quelque chose de passé")

    def test_absence_qui_retire_beaucoup_de_postes(self):
        ana = self.compte("ana@exemple.org", modele="Organiste")
        organiste = Fonction.objects.get(nom="Organiste")
        for n in range(7):
            debut = now() + timedelta(days=10 + n)
            office = Office.objects.create(type=self.messe, debut=debut, fin=debut + timedelta(hours=1), publie=True)
            Poste.objects.create(office=office, fonction=organiste, personne=ana)
        Absence.objects.create(personne=ana, debut=now() + timedelta(days=5), fin=now() + timedelta(days=30))
        page = self.client.get(reverse("absences")).content.decode()
        self.assertIn("<details>", page)
        self.assertIn("data-confirmer", page)
        Instance.objects.update(sans_confirmation=["valider_absence"])
        self.assertNotIn("data-confirmer", self.client.get(reverse("absences")).content.decode())


class CorrectifsTests(PlanningBase):
    def test_doublons_avec_un_compte_reserves_a_qui_voit_les_utilisateurs(self):
        from .models import doublons_email

        Exterieur.objects.create(nom="Passage", email="ana@exemple.org")
        compte = self.compte("ana@exemple.org")
        self.assertTrue(doublons_email())
        self.assertFalse(doublons_email(comptes=False))
        Exterieur.objects.create(nom="Autre", email="ANA@exemple.org")
        self.assertTrue(doublons_email(comptes=False))
        self.assertTrue(compte)
        erreurs = StringIO()
        call_command("duplicate_emails", stdout=StringIO(), stderr=erreurs)
        self.assertIn("pages « Utilisateurs » ou « Extérieurs »", erreurs.getvalue())


class AbsenceMotifTests(AffectationBase):
    def absence(self, debut, **champs):
        return Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(days=1), etat=Absence.Etat.VALIDEE, **champs)

    def test_motif_lisible_seulement_par_qui_valide(self):
        self.absence(now(), motif="Rendez-vous médical")  # mois en cours : « dans 5 jours » échouait en fin de mois
        lecteur = self.compte("lect@exemple.org", "voir_absences")
        for adresse in ("absences", "absences_planning"):
            self.entrer(self.responsable)
            self.assertContains(self.client.get(reverse(adresse)), "Rendez-vous médical")
            self.entrer(lecteur)
            reponse = self.client.get(reverse(adresse))
            self.assertContains(reponse, "ana Test")
            self.assertNotContains(reponse, "Rendez-vous médical")
        self.entrer(self.ana)
        self.assertContains(self.client.get(reverse("absences")), "Rendez-vous médical")  # le sien
        self.assertContains(self.client.get(reverse("absence_creer")), "Ne donnez aucun détail personnel")

    def test_effacement_des_absences_passees(self):
        from django.core.management import call_command

        donnees.valider(Instance.objects.get())
        vieille = self.absence(now() - timedelta(days=400), motif="x")
        recente = self.absence(now() - timedelta(days=40))
        a_venir = self.absence(now() + timedelta(days=10))
        for _ in range(2):  # idempotent
            call_command("erase_data", stdout=mock.Mock())
        self.assertEqual(set(Absence.objects.all()), {recente, a_venir})
        Instance.objects.update(durees_donnees={"absence_passee": 1})
        call_command("erase_data", stdout=mock.Mock())
        self.assertEqual(set(Absence.objects.all()), {a_venir})


class EffacementAnciensOfficesTests(AffectationBase):
    def test_vieil_office_perd_ses_personnes_et_sa_note(self):
        from django.core.management import call_command

        donnees.valider(Instance.objects.get())
        self.affecter(self.ana)
        Candidature.objects.create(office=self.office, fonction=self.poste.fonction, personne=self.responsable)
        Office.objects.filter(pk=self.office.pk).update(note="avec Marie", debut=now() - timedelta(days=800, hours=1), fin=now() - timedelta(days=800))
        recent = self.creer("2100-04-04")[-1]
        Office.objects.filter(pk=recent.pk).update(note="garde", debut=now() - timedelta(days=31, hours=1), fin=now() - timedelta(days=31))
        Poste.objects.filter(office=recent).update(personne=self.ana)
        for _fois in range(2):  # idempotent
            call_command("erase_data", stdout=mock.Mock())
        self.office.refresh_from_db(), recent.refresh_from_db()
        self.assertEqual(self.office.note, "")
        self.assertTrue(self.office.poste_set.exists())
        self.assertFalse(self.office.poste_set.exclude(personne=None, exterieur=None).exists())
        self.assertFalse(Candidature.objects.filter(office=self.office).exists())
        self.assertEqual(recent.note, "garde")
        self.assertTrue(recent.poste_set.filter(personne=self.ana).exists())


    def test_note_de_reunion_seule(self):
        donnees.valider(Instance.objects.get())
        Office.objects.filter(pk=self.office.pk).update(note_reunion="Marie absente", debut=now() - timedelta(days=800, hours=1), fin=now() - timedelta(days=800))
        call_command("erase_data", stdout=mock.Mock())
        self.office.refresh_from_db()
        self.assertEqual(self.office.note_reunion, "")


class FusionTests(AffectationBase):
    """Transférer une fonction vers une autre ; retirer une fonction d'un office."""

    def setUp(self):
        super().setUp()
        self.ancienne, self.nouvelle = self.poste.fonction, Fonction.objects.get(nom="Chantre")

    def transferer(self):
        reponse = self.client.post(reverse("fonction_transferer", args=[self.ancienne.pk]), {"vers": self.nouvelle.pk, "supprimer": "on", "confirmer": "on"})
        self.assertEqual(reponse.status_code, 302)

    def test_une_personne_ne_garde_qu_un_poste(self):
        for confirme in (True, False):  # le poste confirmé est gardé, qu'il soit l'ancien ou le nouveau
            with self.subTest(confirme=confirme), transaction.atomic():
                self.office.poste_set.filter(fonction=self.nouvelle).delete()
                Poste.objects.filter(pk=self.poste.pk).update(personne=self.ana, confirme=confirme)
                autre = Poste.objects.create(office=self.office, fonction=self.nouvelle, personne=self.ana, confirme=not confirme)
                self.transferer()
                postes = self.office.poste_set.filter(fonction=self.nouvelle)
                garde, vide = (self.poste.pk, autre.pk) if confirme else (autre.pk, self.poste.pk)
                self.assertEqual({p.pk: (p.personne, p.confirme) for p in postes}, {garde: (self.ana, True), vide: (None, False)})
                transaction.set_rollback(True)

    def test_avis_en_attente(self):
        Poste.objects.filter(pk=self.poste.pk).update(personne=self.ana)
        AvisEnAttente.objects.create(office=self.office, personne=self.ana, fonctions=[self.ancienne.pk])
        self.transferer()
        self.assertEqual(AvisEnAttente.objects.get().fonctions, [self.nouvelle.pk])
        self.assertEqual(en_attente(self.responsable), {})

    def test_proposition_sans_poste(self):
        self.office.regler_besoins({self.ancienne: 2})
        Candidature.objects.create(office=self.office, fonction=self.ancienne, personne=self.ana)
        self.office.regler_besoins({self.ancienne: 1, self.nouvelle: 0})
        self.assertTrue(Candidature.objects.exists())
        self.office.regler_besoins({self.ancienne: 0})
        self.assertFalse(Candidature.objects.exists())


class MasseTests(AffectationBase):
    """Actions sur les offices cochés : affecter à…, supprimer."""

    def setUp(self):
        super().setUp()
        self.creer("2100-03-14")
        self.creer("2100-03-21")
        Office.objects.update(publie=True)
        Notification.objects.all().delete()
        self.offices = list(Office.objects.order_by("debut"))
        self.pks = [o.pk for o in self.offices]
        self.fonction = self.poste.fonction

    def envoyer(self, nom, **donnees):
        return self.client.post(reverse(nom), donnees)

    def tenus(self, personne):
        return [p.office_id for p in Poste.objects.filter(personne=personne).order_by("office__debut")]

    def absence(self):
        debut = self.offices[1].debut - timedelta(hours=1)
        Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(hours=3), etat=Absence.Etat.VALIDEE)

    def test_apercu_absence_et_un_seul_message(self):
        self.absence()
        lignes = masse.plan_affectation(masse.selectionner(self.responsable, self.pks), self.fonction, self.ana)
        self.assertEqual([l.possible for l in lignes], [True, False, True])
        self.assertEqual(self.tenus(self.ana), [])  # l'aperçu n'enregistre rien
        masse.affecter_en_masse(self.responsable, self.offices, self.fonction, self.ana)
        self.assertEqual(self.tenus(self.ana), [self.pks[0], self.pks[2]])
        self.assertEqual(self.avis(self.ana), ["Votre présence est prévue à 2 offices."])

    def test_requetes_sans_rapport_avec_le_nombre_de_personnes_ni_d_offices(self):
        def mesurer(pks):
            offices = masse.selectionner(self.responsable, pks)
            with CaptureQueriesContext(connection) as requetes:
                trouves = masse.candidats(offices, self.fonction)
            return len(requetes), len(trouves), offices

        n, personnes, _offices = mesurer(self.pks[:1])
        for i in range(4):
            self.fonction.personnes.add(self.compte(f"p{i}@exemple.org"))
        plus, toutes, offices = mesurer(self.pks)
        self.assertEqual((plus, toutes), (n, personnes + 4))
        with self.assertNumQueries(0):
            self.assertTrue(masse.ligne(offices[0], self.fonction, self.ana, {}, {}, False).possible)

    def test_les_plus_disponibles_d_abord(self):
        self.absence()
        trouves = masse.candidats(masse.selectionner(self.responsable, self.pks), self.fonction)
        self.assertEqual([c["titulaire"] for c in trouves], [self.responsable, self.ana])

    def test_selection_ouvre_par_personne(self):
        Office.objects.filter(pk__in=self.pks[:2]).update(serie=uuid4())
        reponse = self.client.get(reverse("attribution"), {"o": self.pks[0], "series": "1"})
        premiere = Fonction.objects.filter(poste__office__in=self.pks[:2]).first()  # la première des rôles demandés, dans l'ordre affiché
        self.assertIn(f"view=person&role={premiere.pk}&from=2100-03-07&to=2100-03-14&o={self.pks[0]}&o={self.pks[1]}", reponse.url)

    def test_suppression(self):
        self.affecter(self.ana)
        Notification.objects.all().delete()
        self.envoyer("masse_supprimer", o=self.pks[:2])  # sans la confirmation
        self.assertEqual(Office.objects.count(), 3)
        self.envoyer("masse_supprimer", o=self.pks[:2], confirmer="on")
        self.assertEqual([o.pk for o in Office.objects.all()], self.pks[2:])
        self.assertEqual(len(self.avis(self.ana)), 1)

    def test_droits(self):
        self.entrer(self.ana)
        self.assertEqual(self.envoyer("masse_supprimer", o=self.pks, confirmer="on").status_code, 403)
        self.assertEqual(self.client.get(reverse("attribution"), {"o": self.pks}).status_code, 403)
        self.assertEqual(self.envoyer("attribution_lot", role=self.fonction.pk, person=f"u{self.ana.pk}", lot="feast").status_code, 403)
        with self.assertRaises(PermissionDenied):
            masse.affecter_en_masse(self.ana, self.offices, self.fonction, self.ana)
        with self.assertRaises(PermissionDenied):
            masse.supprimer_en_masse(self.ana, self.offices)
        self.assertEqual(Office.objects.count(), 3)
        self.assertNotContains(self.client.get(reverse("planning") + "?view=month&date=2100-03-01&select=1"), 'id="selection"')

    def test_mode_selection(self):
        reponse = self.client.get(reverse("planning") + "?view=month&date=2100-03-01&select=1")
        self.assertContains(reponse, 'name="o" value="%d"' % self.pks[0])
        self.assertContains(reponse, f'formaction="{reverse("attribution")}"')


class AttributionTests(AffectationBase):
    """Écran des rôles : chaque choix est enregistré sans prévenir, « Prévenir » envoie un seul message par personne."""

    PERIODE = "?from=2100-03-01&to=2100-03-31"

    def setUp(self):
        super().setUp()
        self.creer("2100-03-14")
        Office.objects.update(publie=True)
        Notification.objects.all().delete()
        self.postes = list(Poste.objects.filter(fonction=self.poste.fonction).order_by("office__debut"))
        self.bea = self.compte("bea@exemple.org", modele="Organiste")
        self.poste.fonction.personnes.add(self.bea)

    def choisir(self, titulaire, rang=0):
        poste = self.postes[rang]
        reponse = self.client.post(reverse("poste_affecter_attente", args=[poste.pk]), {"titulaire": f"u{titulaire.pk}" if titulaire else ""})
        poste.refresh_from_db()
        return reponse

    def prevenir(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("attribution_prevenir"))

    def page(self, suite=PERIODE):
        return self.client.get(reverse("attribution") + suite)

    def test_grille(self):
        [office] = [o for o in self.creer("2100-04-01") if o.debut.month == 4]
        reponse = self.page()
        self.assertEqual(len(reponse.context["offices"]), 2)
        self.assertNotIn(office, reponse.context["offices"])
        self.assertContains(reponse, reverse("poste_affecter_attente", args=[self.poste.pk]))
        self.assertNotContains(reponse, f'"{reverse("poste_affecter", args=[self.poste.pk])}"')
        self.assertContains(self.client.get(reverse("planning") + "?date=2100-03-07"), reverse("attribution"))
        self.assertContains(self.client.get(reverse("planning") + "?date=2100-03-07"), f'"{reverse("poste_affecter", args=[self.poste.pk])}"')
        formulaire = self.client.get(reverse("poste_affecter_attente", args=[self.poste.pk]))
        self.assertContains(formulaire, f'hx-post="{reverse("poste_affecter_attente", args=[self.poste.pk])}"')

    def test_periode(self):
        self.assertEqual(self.page("").status_code, 200)
        self.assertContains(self.page("?from=2100-03-01&to=2102-03-01"), "Un an au plus.")
        self.assertEqual(self.page("?from=nimporte&to=").context["offices"], [])

    def test_un_seul_message_par_personne(self):
        for rang in (0, 1):
            self.choisir(self.ana, rang)
        self.assertEqual(self.postes[0].personne, self.ana)
        self.assertEqual((self.avis(self.ana), mail.outbox), ([], []))
        self.assertContains(self.page(), "Prévenir (1)")
        with avec_mail():
            self.prevenir()
            self.prevenir()  # rien de plus
        textes = "Votre présence est prévue : Messe, dimanche 7 mars 2100, 10:30 ; Messe, dimanche 14 mars 2100, 10:30"
        self.assertEqual(self.avis(self.ana), [textes])
        [message] = mail.outbox
        self.assertEqual(message.to, [self.ana.email])
        self.assertIn(textes, message.body)
        self.assertContains(self.page(), "Prévenir (0)")

    def test_retrait_et_ajout(self):
        self.affecter(self.ana)
        Notification.objects.all().delete()
        self.choisir(self.bea)
        self.choisir(self.ana, 1)
        self.prevenir()
        [texte] = self.avis(self.ana)
        self.assertIn("Votre présence est prévue : Messe, dimanche 14 mars", texte)
        self.assertIn("Votre présence n'est plus prévue : Messe, dimanche 7 mars", texte)
        self.assertEqual(self.avis(self.bea), ["Votre présence est prévue : Messe, dimanche 7 mars 2100, 10:30"])
        self.assertEqual(mail.outbox, [])  # aucun serveur d'e-mails réglé

    def test_choix_annule_n_envoie_rien(self):
        self.affecter(self.ana)
        Notification.objects.all().delete()
        self.choisir(self.bea)
        self.choisir(self.ana)
        self.assertFalse(AvisEnAttente.objects.exists())
        self.prevenir()
        self.assertFalse(Notification.objects.exists())

    def test_rien_pour_soi_ni_pour_un_brouillon(self):
        self.choisir(self.responsable)
        Office.objects.update(publie=False)
        self.choisir(self.ana, 1)
        self.assertEqual(self.postes[1].personne, self.ana)
        self.assertFalse(AvisEnAttente.objects.exists())

    def test_notifications_coupees(self):
        Utilisateur.objects.filter(pk=self.ana.pk).update(sans_notifications=[Notification.Genre.PRESENCE])
        self.choisir(self.ana)
        with avec_mail():
            self.prevenir()
        self.assertEqual((self.avis(self.ana), mail.outbox), ([], []))

    def test_retrait_puis_office_supprime(self):
        """Elle se croit encore attendue : la suppression doit lui être dite."""
        self.affecter(self.ana)
        Notification.objects.all().delete()
        self.choisir(None)
        self.client.post(reverse("office_supprimer", args=[self.office.pk]))
        self.assertEqual(self.avis(self.ana), ["Office supprimé : Messe, dimanche 7 mars 2100, 10:30"])

    def test_office_annule(self):
        self.choisir(self.ana)
        Office.objects.update(annule=True)
        self.prevenir()
        self.assertEqual(self.avis(self.ana), [])

    def test_serveur_en_panne(self):
        self.choisir(self.ana)
        self.choisir(self.bea, 1)
        with avec_mail(), mock.patch("planning.avis.envoyer_compte", side_effect=ConnectionRefusedError("ana@exemple.org")) as envoi:
            with self.assertLogs("planning.avis", "ERROR") as journal:
                self.prevenir()
        self.assertEqual(envoi.call_count, 1)  # on n'attend pas pour chacun
        self.assertNotIn("@", "".join(journal.output))
        self.assertEqual((len(self.avis(self.ana)), len(self.avis(self.bea))), (1, 1))

    def test_droits(self):
        self.choisir(self.ana)
        self.entrer(self.ana)
        self.assertEqual(self.page().status_code, 403)
        self.assertEqual(self.prevenir().status_code, 403)
        self.assertEqual(self.choisir(self.bea).status_code, 403)
        self.assertNotContains(self.client.get(reverse("planning")), reverse("attribution"))
        self.assertEqual((self.postes[0].personne, self.avis(self.ana)), (self.ana, []))

    def cocher(self, titulaire, rang=0, coche=True):
        poste = self.postes[rang]
        donnees = {"office": poste.office_id, "role": poste.fonction_id, "person": f"u{titulaire.pk}"}
        reponse = self.client.post(reverse("attribution_cocher"), donnees | ({"coche": "1"} if coche else {}))
        poste.refresh_from_db()
        return reponse

    def test_par_personne(self):
        self.cocher(self.ana)
        self.assertEqual((self.postes[0].personne, self.avis(self.ana)), (self.ana, []))
        suite = f"{self.PERIODE}&view=person&role={self.poste.fonction.pk}&person=u{self.ana.pk}"
        self.assertEqual([l.deja for l in self.page(suite).context["lignes"]], [True, False])
        self.assertEqual(self.page().context["vue"], "person")  # choix retenu
        self.assertEqual(self.page(self.PERIODE + "&view=grid").context["vue"], "grid")
        self.cocher(self.ana, coche=False)
        self.assertIsNone(self.postes[0].personne)
        self.assertFalse(AvisEnAttente.objects.exists())

    def test_raccourcis(self):
        Office.objects.update(serie=uuid4())
        suite = f"{self.PERIODE}&view=person&role={self.poste.fonction.pk}&person=u{self.ana.pk}"
        reponse = self.page(suite)
        repere = self.postes[0].office_id
        lots = {r["lot"]: (r["possibles"], len(r["impossibles"])) for r in reponse.context["raccourcis"]}
        self.assertEqual(lots, {f"series-{repere}": (2, 0), "feast": (2, 0)})
        self.assertContains(reponse, "2 possibles, 0 impossibles")
        self.assertContains(reponse, "(tous ceux à venir)")
        donnees = {"role": self.poste.fonction.pk, "person": f"u{self.ana.pk}", "lot": f"series-{repere}"}
        self.client.post(reverse("attribution_lot"), donnees)
        self.assertEqual(Poste.objects.filter(personne=self.ana).count(), 2)
        self.assertEqual(self.avis(self.ana), [])  # on prévient à la fin

    def test_creneaux(self):
        self.creer("2100-03-09", heure="18:00")  # un mardi isolé : créneau rare
        suite = f"{self.PERIODE}&view=person&role={self.poste.fonction.pk}&person=u{self.ana.pk}"
        reponse = self.page(suite)
        [c] = reponse.context["creneaux"]
        self.assertEqual((c["nom"], len(c["libres"]), len(c["prevus"])), ("Tous les dimanches à 10:30", 2, 0))
        self.assertEqual(len(reponse.context["rares"]), 1)
        self.assertContains(reponse, "Garder comme habitude")
        donnees = {"role": self.poste.fonction.pk, "person": f"u{self.ana.pk}", "lot": "selection", "o": [l.office.pk for l in c["lignes"]]}
        self.client.post(reverse("attribution_lot"), donnees)
        self.assertEqual(Poste.objects.filter(personne=self.ana).count(), 2)
        self.assertContains(self.page(suite), "Retirer partout")
        self.poste.fonction.personnes.remove(self.ana)  # se retire même sans plus la fonction
        self.client.post(reverse("attribution_lot"), donnees | {"retirer": "1"})
        self.assertFalse(Poste.objects.filter(personne=self.ana).exists())
        self.assertFalse(AvisEnAttente.objects.exists())

    def test_hors_du_menu(self):
        menu = self.client.get(reverse("planning")).context["menu"]
        self.assertNotIn("attribution", [e["nom"] for _titre, groupe in menu for e in groupe])

    def test_apres_un_choix_propose_la_serie(self):
        Office.objects.update(serie=None)
        self.choisir(self.ana)
        reponse = self.page(self.PERIODE + "&view=grid")
        self.assertEqual([(r["possibles"], r["lot"].split("-")[0]) for r in reponse.context["raccourcis"]], [(1, "day")])

    def test_mois_demande(self):
        reponse = self.page("?view=person&month=2100-03")
        self.assertEqual(len(reponse.context["offices"]), 2)
        self.assertEqual(self.page("?view=person&month=n").status_code, 200)

    def test_jamais_d_office_passe(self):
        Office.objects.filter(pk=self.postes[0].office_id).update(
            debut=make_aware(datetime(2020, 1, 1, 10)), fin=make_aware(datetime(2020, 1, 1, 11))
        )
        for suite in ("?from=2020-01-01&to=2100-03-31", "?from=2020-01-01&to=2020-01-31"):
            self.assertNotIn(self.postes[0].office, self.page(suite + "&view=grid").context["offices"])
        self.cocher(self.ana)
        self.assertIsNone(self.postes[0].personne)

    def test_filtres(self):
        Poste.objects.filter(office=self.postes[0].office_id).update(personne=self.ana)
        complet, autre = self.postes[0].office, self.postes[1].office
        self.assertEqual(self.page().context["offices"], [autre])
        self.assertEqual(self.page(self.PERIODE + "&hide=0").context["offices"], [complet, autre])
        self.assertEqual(self.page(self.PERIODE + "&hide=0&hide=1").context["offices"], [autre])
        self.assertEqual(self.page(f"{self.PERIODE}&hide=0&services=type={complet.type_id}&days=feast").context["offices"], [complet, autre])
        lundi = Office.objects.create(type=complet.type, debut=make_aware(datetime(2100, 3, 8, 10)), fin=make_aware(datetime(2100, 3, 8, 11)))
        self.assertIn(lundi, self.page(self.PERIODE + "&hide=0").context["offices"])
        self.assertNotIn(lundi, self.page(self.PERIODE + "&hide=0&days=feast").context["offices"])

    def test_annuler(self):
        self.choisir(self.ana)
        annuler = self.page().context["annuler"]
        self.assertEqual(annuler[:2], [self.postes[0].pk, ""])
        self.assertIsNone(self.page().context["annuler"])  # proposé une seule fois
        self.client.post(reverse("poste_affecter_attente", args=[annuler[0]]), {"titulaire": annuler[1]})
        self.postes[0].refresh_from_db()
        self.assertIsNone(self.postes[0].personne)

    def test_liste_directe(self):
        page = self.client.get(reverse("poste_affecter_attente", args=[self.poste.pk]))
        self.assertContains(page, f'<button name="titulaire" value="u{self.ana.pk}"')
        self.assertNotContains(page, "<select")

    def test_requetes_independantes_du_nombre_d_offices(self):
        self.choisir(self.ana)
        for vue in ("grid", "person"):
            suite = f"?from=2100-03-01&to=2100-05-31&hide=0&days=feast&view={vue}&role={self.poste.fonction.pk}&person=u{self.ana.pk}"
            self.page(suite)
            with CaptureQueriesContext(connection) as avant:
                self.page(suite)
            self.creer("2100-04-04" if vue == "grid" else "2100-05-02")
            with CaptureQueriesContext(connection) as apres:
                self.page(suite)
            self.assertEqual(len(apres), len(avant))

    def test_role_tenu_sans_plus_la_fonction(self):
        self.choisir(self.ana)
        self.poste.fonction.personnes.remove(self.ana)
        suite = f"{self.PERIODE}&view=person&role={self.poste.fonction.pk}&person=u{self.ana.pk}"
        self.assertEqual([(l.deja, l.motif) for l in self.page(suite).context["lignes"]], [(True, ""), (False, "n'a plus cette fonction")])
        self.cocher(self.ana, coche=False)
        self.assertIsNone(self.postes[0].personne)
        self.assertNotIn(f"u{self.ana.pk}", self.page(suite).context["personnes"])

    def test_personne_partie(self):
        self.choisir(self.ana)
        self.choisir(self.bea, 1)
        anonymiser(self.ana)
        self.assertEqual(self.page().context["a_prevenir"], [self.bea])
        self.prevenir()
        self.assertEqual([n.destinataire for n in Notification.objects.all()], [self.bea])

    def test_case_refusee_si_absente(self):
        debut = self.postes[0].office.debut
        Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(hours=1), etat=Absence.Etat.VALIDEE)
        self.cocher(self.ana)
        self.assertIsNone(self.postes[0].personne)
        self.entrer(self.ana)
        self.assertEqual(self.cocher(self.ana, 1).status_code, 403)

    def test_alertes_et_charge(self):
        self.choisir(self.ana)
        self.choisir(self.ana, 1)
        debut = self.postes[0].office.debut
        Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(hours=1), etat=Absence.Etat.VALIDEE)
        Poste.objects.create(office=self.postes[1].office, fonction=self.poste.fonction, personne=self.ana)
        for vue in ("grid", "person"):
            reponse = self.page(f"{self.PERIODE}&hide=0&view={vue}&role={self.poste.fonction.pk}&person=u{self.ana.pk}")
            textes = [t for _o, _t, liste in reponse.context["alertes"] for t in liste]
            self.assertIn("absence validée", textes)
            self.assertTrue(any(t.startswith("plusieurs rôles") for t in textes))
            self.assertEqual([(t, n) for t, n, _r in reponse.context["charge"] if n], [(self.ana, 2)])
            self.assertIn((self.bea, 0), [(t, n) for t, n, _r in reponse.context["charge"]])

    def test_menage_des_offices_passes(self):
        self.choisir(self.ana)
        Office.objects.update(debut=make_aware(datetime(2020, 1, 1, 10)), fin=make_aware(datetime(2020, 1, 1, 11)))
        Instance.objects.update(rappels_le=None)
        self.page()
        self.assertFalse(AvisEnAttente.objects.exists())


class HabitudeTests(AffectationBase):
    """« Tous les dimanches à la messe de 10h30, c'est Ana » : postes vides seulement, sans prévenir, chaque date à confirmer."""

    def setUp(self):
        super().setUp()
        self.mode("confirmer")
        self.creer("2100-03-14")
        self.creer("2100-03-15")  # lundi
        self.creer("2100-03-21", heure="18:00")
        Office.objects.update(publie=True)
        Notification.objects.all().delete()
        self.orgue = self.poste.fonction
        self.bea = self.compte("bea@exemple.org", modele="Organiste")
        self.orgue.personnes.add(self.bea)

    def garder(self, titulaire=None, **champs):
        titulaire = titulaire or self.ana
        donnees = {"qui": masse.cle(titulaire), "fonction": self.orgue.pk, "type": self.messe.pk, "jour": 6, "heure": "10:30", "debut": "2027-01-01", "fin": ""}
        return self.client.post(reverse("habitude_creer"), donnees | champs, follow=True)

    def changer(self, habitude, **champs):
        donnees = {"type": habitude.type_id, "jour": habitude.jour, "heure": "10:30", "debut": habitude.debut.isoformat(), "fin": ""}
        return self.client.post(reverse("habitude_modifier", args=[habitude.pk]), donnees | champs, follow=True)

    def tenus(self, personne):
        return jours(p.office for p in Poste.objects.filter(personne=personne).order_by("office__debut"))

    def absence(self, jour):
        debut = make_aware(datetime.combine(date.fromisoformat(jour), time(9)))
        Absence.objects.create(personne=self.ana, debut=debut, fin=debut + timedelta(hours=4), etat=Absence.Etat.VALIDEE)

    def test_offices_a_venir_et_avis_groupe(self):
        self.garder()
        self.assertEqual(self.tenus(self.ana), ["2100-03-07", "2100-03-14"])
        self.assertFalse(Poste.objects.filter(personne=self.ana, confirme=True).exists())
        self.assertFalse(Notification.objects.exists())
        self.client.post(reverse("attribution_prevenir"))
        [texte] = self.avis(self.ana)
        self.assertIn("7 mars 2100", texte)
        self.assertIn("14 mars 2100", texte)

    def test_offices_crees_ensuite_quelle_que_soit_la_serie(self):
        self.garder(fin="2100-04-11")
        self.creer("2100-04-03", repetition="jour", occurrences=16)
        self.assertEqual(self.tenus(self.ana)[2:], ["2100-04-04", "2100-04-11"])
        self.assertFalse(Notification.objects.exists() or AvisEnAttente.objects.filter(office__publie=False).exists())
        self.creer("2100-04-04", type=TypeOffice.objects.get(nom="Vêpres").pk)
        self.assertEqual(len(self.tenus(self.ana)), 4)

    def test_office_deplace(self):
        self.garder()
        lundi = Office.objects.get(debut__date="2100-03-15")
        self.modifier(lundi, titre="Patronale")
        self.assertEqual(len(self.tenus(self.ana)), 2)
        Notification.objects.all().delete()
        self.modifier(lundi, date="2100-03-28")
        self.assertEqual(self.tenus(self.ana)[-1], "2100-03-28")
        self.assertEqual(self.avis(self.ana), [])  # attend « Prévenir »
        self.assertTrue(AvisEnAttente.objects.filter(office=lundi, personne=self.ana, fonctions=[]).exists())

    def test_ne_remplace_jamais_et_ne_revient_pas_sur_un_refus(self):
        self.affecter(self.bea)
        self.garder()
        self.assertEqual((self.tenus(self.bea), self.tenus(self.ana)), (["2100-03-07"], ["2100-03-14"]))
        self.affecter(None, Poste.objects.get(personne=self.ana))  # comme un refus
        self.modifier(Office.objects.get(debut__date="2100-03-14"), note="Salle froide")
        self.changer(Habitude.objects.get(), fin="2100-12-31")
        self.assertEqual(self.tenus(self.ana), [])
        self.assertEqual(self.garder(self.bea).status_code, 200)
        self.assertEqual(self.tenus(self.bea), ["2100-03-07", "2100-03-14"])

    def test_absente_poste_vide_et_signale(self):
        self.absence("2100-03-14")
        self.assertContains(self.garder(), "absence validée")
        self.assertEqual(self.tenus(self.ana), ["2100-03-07"])
        self.absence("2100-04-04")
        self.creer("2100-04-04")
        self.assertContains(self.client.get(reverse("accueil")), "Habitude non suivie, poste laissé vide")
        self.assertEqual(self.tenus(self.ana), ["2100-03-07"])
        page = self.client.get(reverse("attribution") + f"?from=2100-03-01&to=2100-03-31&view=person&role={self.orgue.pk}&person=u{self.ana.pk}")
        [habitude] = page.context["habitudes"]
        self.assertEqual([l.motif for l in habitude.manques], ["absence validée"] * 2)
        self.assertContains(page, reverse("habitude_arreter", args=[habitude.pk]))

    def test_motif_tu_a_qui_n_affecte_pas(self):
        self.garder()
        self.absence("2100-04-04")
        self.entrer(self.compte("cree@exemple.org", "voir_planning", "voir_brouillons", "creer_office"))
        self.creer("2100-04-04")
        self.creer("2100-04-11")
        self.assertNotContains(self.client.get(reverse("accueil")), "absence validée")
        self.assertEqual(self.tenus(self.ana)[-1], "2100-04-11")  # voulu par qui a gardé l'habitude

    def test_fonction_perdue(self):
        self.garder()
        self.orgue.personnes.remove(self.ana)
        self.creer("2100-04-04")
        self.assertEqual(len(self.tenus(self.ana)), 2)

    def test_droits_et_saisies_refusees(self):
        self.garder()
        self.assertContains(self.garder(), "Cette habitude existe déjà.")
        self.assertContains(self.garder(jour=0, fin="2026-01-01"), "Cette date doit suivre la première.")
        sans = self.compte("eve@exemple.org")
        self.garder(sans)
        sans.competences.add(Fonction.objects.get(nom="Trompettiste"))
        self.assertContains(self.garder(sans), "Cette personne n&#x27;a pas cette fonction.")
        habitude = Habitude.objects.get()
        self.entrer(self.ana)
        for nom, args in (("habitude_creer", []), ("habitude_modifier", [habitude.pk]), ("habitude_arreter", [habitude.pk])):
            self.assertEqual(self.client.post(reverse(nom, args=args)).status_code, 403)

    def test_formulaire_prerempli_depuis_un_raccourci(self):
        page = self.client.get(reverse("attribution") + f"?from=2100-03-01&to=2100-03-31&view=person&role={self.orgue.pk}&person=u{self.ana.pk}")
        self.assertContains(page, "Garder comme habitude")
        form = self.client.get(reverse("habitude_creer") + f"?person=u{self.ana.pk}&role={self.orgue.pk}&service={self.office.pk}").context["form"]
        self.assertEqual([form[n].value() for n in ("qui", "type", "jour", "heure")], [f"u{self.ana.pk}", self.messe.pk, 6, time(10, 30)])

    def test_modifier(self):
        self.garder()
        habitude = Habitude.objects.get()
        self.changer(habitude, jour=0)
        self.assertEqual(self.tenus(self.ana), ["2100-03-07", "2100-03-14", "2100-03-15"])
        habitude.refresh_from_db()
        self.changer(habitude, jour=6, retirer="on")
        self.assertEqual(self.tenus(self.ana), ["2100-03-07", "2100-03-14"])

    def test_arreter(self):
        for retirer, restent in (({}, 2), ({"retirer": "on"}, 0)):
            with self.subTest(retirer=retirer):
                self.garder()
                adresse = reverse("habitude_arreter", args=[Habitude.objects.get().pk])
                self.assertContains(self.client.get(adresse), "Retirer aussi cette personne de 2 offices à venir")
                self.client.post(adresse, retirer)
                self.assertFalse(Habitude.objects.exists())
                self.assertEqual(len(self.tenus(self.ana)), restent)
        self.assertFalse(Notification.objects.exists())

    def test_exterieur_depart_et_export(self):
        from .export import planning

        passage = Exterieur.objects.create(nom="De passage")
        passage.competences.add(self.orgue)
        self.garder(passage)
        self.assertEqual(Poste.objects.filter(exterieur=passage).count(), 2)
        self.assertEqual([h["quand"] for h in planning(passage)["habitudes"]], ["Tous les dimanches à 10:30"])
        self.garder(jour=0)
        anonymiser(passage)
        self.assertEqual([h.titulaire for h in Habitude.objects.all()], [self.ana])
        anonymiser(self.ana)
        self.assertFalse(Habitude.objects.exists())

    def test_fusion_de_fonctions_et_transfert_de_type(self):
        chantre, vepres = Fonction.objects.get(nom="Chantre"), TypeOffice.objects.get(nom="Vêpres")
        commun = {"personne": self.ana, "type": self.messe, "jour": 6, "heure": time(10, 30), "debut": date(2027, 1, 1)}
        Habitude.objects.create(fonction=self.orgue, **commun)
        gardee = Habitude.objects.create(fonction=chantre, **commun)
        autre = Habitude.objects.create(fonction=self.orgue, **commun | {"jour": 1})
        self.client.post(reverse("fonction_transferer", args=[self.orgue.pk]), {"vers": chantre.pk, "supprimer": "on", "confirmer": "on"})
        self.assertEqual({(h.pk, h.fonction) for h in Habitude.objects.all()}, {(gardee.pk, chantre), (autre.pk, chantre)})
        self.client.post(reverse("type_transferer", args=[self.messe.pk]), {"vers": vepres.pk, "confirmer": "on"})
        self.assertEqual({h.type for h in Habitude.objects.all()}, {vepres})
        self.assertContains(self.client.get(reverse("type_supprimer", args=[vepres.pk])), "supprimées avec : 2.")

    def test_habitude_terminee_effacee(self):
        donnees.valider(Instance.objects.get())
        commun = {"personne": self.ana, "fonction": self.orgue, "type": self.messe, "jour": 6, "heure": time(10, 30), "debut": date(2015, 1, 1)}
        Habitude.objects.create(**commun, fin=date(2016, 1, 1))
        gardee = Habitude.objects.create(**commun)
        call_command("erase_data", stdout=mock.Mock())
        self.assertEqual(list(Habitude.objects.all()), [gardee])


class TypesLotTests(Base):
    """Types d'office cochés : rangés dans un groupe ou supprimés après confirmation."""

    def test_grouper_puis_supprimer(self):
        self.entrer(self.compte("lot@example.org", "gerer_types"))
        groupe = GroupeOffice.objects.create(nom="Lot groupe")
        objet = TypeOffice.objects.create(nom="Lot type")
        donnees = {"ids": [objet.pk]}
        self.client.post(reverse("types_lot"), {**donnees, "action": "grouper", "groupe": groupe.pk})
        objet.refresh_from_db()
        self.assertEqual(objet.groupe, groupe)
        self.assertTrue(Journal.objects.filter(action="Types d'office rangés", detail="Lot type").exists())
        self.client.post(reverse("types_ranger"), {"types": [objet.pk], "groupe": ""})
        self.assertTrue(Journal.objects.filter(action="Types d'office rangés", cible="Sans groupe").exists())
        self.client.post(reverse("types_lot"), {**donnees, "action": "supprimer"})
        self.assertTrue(TypeOffice.objects.filter(pk=objet.pk).exists())
        self.client.post(reverse("types_lot"), {**donnees, "action": "supprimer", "confirme": "1"})
        self.assertFalse(TypeOffice.objects.filter(pk=objet.pk).exists())
