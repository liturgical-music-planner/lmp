from datetime import date, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils.timezone import make_aware

from socle.apps import MAITRE
from socle.models import Utilisateur
from socle.tests import Base

from .calendrier_base import importer, lire
from .liturgie import anticipee_par_defaut, avent, calendrier, calendrier_annuel, choix, genres, nature, paques
from .models import BesoinType, Celebration, Office, TypeOffice
from .noms import separer_annee


def annuel(annee, *ajouts):
    return calendrier_annuel(annee, [*lire(), *ajouts])


class CalculTests(TestCase):
    """Cas réels, vérifiés avec les calendriers publiés."""

    def verifier(self, attendus, *ajouts):
        for jour, (nom, couleur) in attendus.items():
            with self.subTest(jour):
                j = annuel(int(jour[:4]), *ajouts)[date.fromisoformat(jour)]
                self.assertEqual((j.nom, j.couleur), (nom, couleur))

    def test_paques_et_avent(self):
        attendus = {2000: (4, 23), 2008: (3, 23), 2019: (4, 21), 2024: (3, 31), 2027: (3, 28), 2038: (4, 25)}
        self.assertEqual({a: (paques(a).month, paques(a).day) for a in attendus}, attendus)
        self.assertEqual([str(avent(a)) for a in (2022, 2023, 2028)], ["2022-11-27", "2023-12-03", "2028-12-03"])

    def test_annee_apres_le_nom(self):
        for texte in ("Noël, année A", "Noël  (année b)", "Noël année paire"):
            self.assertEqual(separer_annee(texte)[0], "Noël")
        self.assertIsNone(separer_annee(" " * 100_000 + "x")[1])  # des minutes avec l'ancienne expression

    def test_temps(self):
        self.verifier(
            {
                "2026-11-29": ("1er dimanche de l'Avent", "violet"),
                "2026-12-13": ("3e dimanche de l'Avent", "rose"),
                "2027-02-10": ("Mercredi des Cendres", "violet"),
                "2027-03-07": ("4e dimanche de Carême", "rose"),
                "2027-03-21": ("Dimanche des Rameaux et de la Passion", "rouge"),
                "2027-03-26": ("Vendredi saint", "rouge"),
                "2027-04-04": ("2e dimanche de Pâques", "blanc"),
                "2027-05-16": ("Dimanche de la Pentecôte", "rouge"),
                "2026-02-01": ("4e dimanche du temps ordinaire", "vert"),
                "2026-11-25": ("Mercredi de la 34e semaine du temps ordinaire", "vert"),
            }
        )

    def test_noel(self):
        self.verifier(
            {
                "2022-12-30": ("La Sainte Famille", "blanc"),  # Noël un dimanche
                "2026-12-27": ("La Sainte Famille", "blanc"),
                "2026-01-04": ("Épiphanie du Seigneur", "blanc"),
                "2026-01-11": ("Baptême du Seigneur", "blanc"),
                "2024-01-07": ("Épiphanie du Seigneur", "blanc"),
                "2024-01-08": ("Baptême du Seigneur", "blanc"),  # Épiphanie le 7 : Baptême le lundi
                "2024-01-14": ("2e dimanche du temps ordinaire", "vert"),
            }
        )

    def test_reports(self):
        self.verifier(
            {
                "2024-04-08": ("Annonciation du Seigneur", "blanc"),  # 25 mars en Semaine sainte
                "2008-03-31": ("Annonciation du Seigneur", "blanc"),  # 25 mars dans l'octave de Pâques
                "2008-03-15": ("Saint Joseph, époux de la Vierge Marie", "blanc"),  # 19 mars en Semaine sainte
                "2023-03-20": ("Saint Joseph, époux de la Vierge Marie", "blanc"),  # un dimanche de Carême
                "2024-12-09": ("Immaculée Conception de la Vierge Marie", "blanc"),  # un dimanche de l'Avent
                "2022-06-23": ("Nativité de saint Jean Baptiste", "blanc"),  # le jour du Sacré-Cœur
                "2022-06-24": ("Sacré-Cœur de Jésus", "blanc"),
            }
        )

    def test_dimanches(self):
        self.verifier(
            {
                "2025-11-02": ("Commémoration de tous les fidèles défunts", "violet"),
                "2025-11-09": ("Dédicace de la basilique du Latran", "blanc"),
                "2027-07-25": ("17e dimanche du temps ordinaire", "vert"),  # saint Jacques omis
                "2027-08-15": ("Assomption de la Vierge Marie", "blanc"),
            }
        )

    def test_memoires(self):
        jours = annuel(2026)
        noms = lambda jour: [c.nom for c in jours[date.fromisoformat(jour)].facultatives]  # noqa: E731
        self.assertEqual(noms("2026-03-07"), ["Saintes Perpétue et Félicité, martyres"])  # Carême : au choix
        self.assertEqual(noms("2026-04-02"), [])  # Jeudi saint
        self.assertEqual(len(noms("2026-02-03")), 2)
        self.assertEqual(jours[date(2026, 6, 13)].nom, "Cœur immaculé de Marie")
        self.assertEqual(noms("2026-06-13"), ["Saint Antoine de Padoue, prêtre et docteur de l'Église"])

    def test_cycles(self):
        jours = annuel(2026) | annuel(2027)
        attendus = {
            (2026, 11, 22): "année A",
            (2026, 11, 29): "année B",
            (2027, 11, 28): "année C",
            (2026, 2, 3): "année paire",
            (2027, 2, 2): "année impaire",
        }
        self.assertEqual({d: jours[date(*d)].annee for d in attendus}, attendus)

    def test_ajouts_de_l_instance(self):
        patron = Celebration(nom="Saint patron", rang="solennite", jour=3, mois=3)
        fete = Celebration(nom="Fête locale", rang="fete", jour=29, mois=9)
        self.verifier({"2027-03-03": ("Saint patron", "blanc"), "2027-09-29": ("Fête locale", "blanc")}, patron, fete)
        # Même jour qu'une solennité du calendrier général : reportée au jour libre le plus proche.
        patron.jour, patron.mois = 15, 8
        self.verifier({"2025-08-15": ("Assomption de la Vierge Marie", "blanc"), "2025-08-14": ("Saint patron", "blanc")}, patron)

    def test_celebrations_possibles(self):
        anticipee = " – anticipée la veille au soir"
        attendus = {
            "2026-12-24": {"nuit": "Nativité du Seigneur, messe de la nuit", "anticipee": "Nativité du Seigneur" + anticipee},
            "2026-12-26": {"anticipee": "La Sainte Famille" + anticipee},
            "2026-04-02": {
                "chrismale": "Messe chrismale",
                "cene": "Messe du soir en mémoire de la Cène du Seigneur",
            },
            "2026-04-03": {},
            "2026-04-04": {"veillee": "Veillée pascale"},
            "2026-05-23": {"anticipee": "Dimanche de la Pentecôte" + anticipee},
            "2026-08-14": {"anticipee": "Assomption de la Vierge Marie" + anticipee},
            "2026-02-07": {
                "marie": "Mémoire de la Vierge Marie le samedi",
                "anticipee": "5e dimanche du temps ordinaire" + anticipee,
            },
            "2026-07-02": {"anticipee": "Saint Thomas, apôtre" + anticipee},
            "2026-02-17": {"cNone": "Les sept saints fondateurs des Servites de Marie"},  # veille des Cendres
            "2026-12-31": {"anticipee": "Sainte Marie, Mère de Dieu" + anticipee, "cNone": "Saint Sylvestre Ier, pape"},
        }
        tous = annuel(2026) | annuel(2027)
        for jour, noms in attendus.items():
            with self.subTest(jour):
                j = date.fromisoformat(jour)
                possibles = choix(tous[j], tous[j + timedelta(days=1)])
                self.assertEqual({cle: p.nom for cle, p in possibles.items() if cle}, noms)
        noel = choix(tous[date(2026, 12, 25)], tous[date(2026, 12, 26)])
        self.assertEqual(list(noel), ["", "nuit", "aurore", "anticipee"])  # saint Étienne est une fête
        self.assertEqual(choix(tous[date(2026, 2, 7)], tous[date(2026, 2, 8)])["anticipee"].annee, "année A")

    def test_anticipee_par_defaut(self):
        tous = annuel(2025) | annuel(2026)
        attendus = {
            "2026-02-07": True,  # samedi ordinaire
            "2026-04-11": True,  # samedi de l'octave de Pâques
            "2026-08-14": True,  # veille de l'Assomption
            "2026-12-24": True,
            "2026-08-15": False,  # l'Assomption, un samedi, l'emporte sur le dimanche
            "2025-12-07": False,  # 2e dimanche de l'Avent, veille de l'Immaculée Conception
            "2026-07-02": False,  # veille d'une simple fête
            "2026-02-03": False,
            "2026-04-04": False,  # Samedi saint
        }
        for jour, attendu in attendus.items():
            with self.subTest(jour):
                j = date.fromisoformat(jour)
                self.assertEqual(anticipee_par_defaut(tous[j], tous[j + timedelta(days=1)]), attendu)

    def test_sans_fetes(self):
        self.assertEqual(calendrier_annuel(2027, [])[date(2027, 12, 25)].nom, "Nativité du Seigneur")


class EcranTests(Base):
    def setUp(self):
        super().setUp()
        self.entrer(self.compte("m@exemple.org", modele=MAITRE))

    def test_vues_du_calendrier(self):
        for vue in ("week", "month", "year", "x"):
            for jour in ("2027-03-15", "1900-01-01", "2200-12-31"):
                with self.subTest(vue=vue, jour=jour):
                    reponse = self.client.get(reverse("calendrier"), {"view": vue, "date": jour})
                    self.assertEqual(reponse.status_code, 200)
        Utilisateur.objects.update(debut_semaine=6)
        semaine = self.client.get(reverse("calendrier"), {"view": "week", "date": "2027-03-15"}).context
        self.assertEqual((semaine["debut"], semaine["fin"]), (date(2027, 3, 14), date(2027, 3, 20)))
        [(_mois, semaines)] = self.client.get(reverse("calendrier"), {"date": "2027-03-15"}).context["mois"]
        self.assertTrue(all(s[0][0].weekday() == 6 for s in semaines))

    def test_reimporter_garde_les_modifications(self):
        self.assertContains(self.client.get(reverse("calendrier_liste")), "importez le calendrier de base")
        self.client.post(reverse("calendrier_importer"))
        total = Celebration.objects.count()
        self.assertEqual(total, len(list(lire())))
        Celebration.objects.filter(nom="Saint Louis").update(nom="Saint Louis, roi", rang="solennite")
        Celebration.objects.filter(nom="Saint Yves, prêtre").delete()
        Celebration.objects.create(nom="Dédicace de notre église", rang="solennite", jour=12, mois=10)
        self.assertEqual(importer(), 1)
        self.assertEqual(Celebration.objects.count(), total + 1)
        self.assertEqual(Celebration.objects.get(nom="Saint Louis, roi").rang, "solennite")

    def test_deplacer_l_ascension_au_dimanche(self):
        importer()
        ascension = Celebration.objects.get(nom="Ascension du Seigneur")
        champs = {"nom": ascension.nom, "rang": "solennite", "couleur": "blanc", "regle": "paques", "decalage": 42}
        self.client.post(reverse("celebration_modifier", args=[ascension.pk]), champs)
        jour = date(2027, 5, 9)
        self.assertEqual(calendrier(jour, jour)[jour].nom, ascension.nom)
        self.assertContains(self.client.get(reverse("planning"), {"date": "2027-05-09"}), ascension.nom)

    def test_saisies_refusees(self):
        for champs in (
            {"regle": "fixe"},
            {"regle": "fixe", "jour": 31, "mois": 2},
            {"regle": "paques"},
            {"regle": "paques", "decalage": 5000},
        ):
            with self.subTest(champs):
                donnees = {"nom": "X", "rang": "fete", "couleur": "blanc"} | champs
                self.assertEqual(self.client.post(reverse("celebration_creer"), donnees).status_code, 200)
        self.assertFalse(Celebration.objects.exists())

    def test_annees_extremes(self):
        Celebration.objects.create(nom="Bissextile", jour=29, mois=2)
        for annee in ("2027", "2028", "1900", "2200", "0", "x", "99999"):
            with self.subTest(annee):
                self.assertEqual(self.client.get(reverse("calendrier_liste"), {"year": annee}).status_code, 200)


class CelebrationDUnOfficeTests(Base):
    def setUp(self):
        super().setUp()
        importer()
        self.entrer(self.compte("m@exemple.org", modele=MAITRE))
        self.messe = TypeOffice.objects.get(nom="Messe")

    def creer(self, jour, **champs):
        donnees = {"type": self.messe.pk, "date": jour, "heure": "18:30"} | champs
        self.reponse = self.client.post(reverse("office_creer"), donnees, follow=True)
        return list(Office.objects.all())

    def choisir(self, office, cle):
        self.client.post(reverse("office_celebration", args=[office.pk]), {"celebration": cle})
        office.refresh_from_db()
        return office.celebration

    def test_choisir(self):
        [office] = self.creer("2100-12-24")
        self.assertContains(self.reponse, "messe de la nuit")  # le choix est proposé dès la création
        self.assertEqual(self.choisir(office, "nuit"), "nuit")
        self.assertEqual(self.choisir(office, "aurore"), "nuit")  # pas un 24 décembre
        page = self.client.get(reverse("planning"), {"date": "2100-12-24"})
        self.assertContains(page, "Nativité du Seigneur, messe de la nuit")
        self.entrer(self.compte("c@exemple.org", modele="Chantre"))
        self.client.post(reverse("office_celebration", args=[office.pk]), {"celebration": ""})
        office.refresh_from_db()
        self.assertEqual(office.celebration, "nuit")

    def test_memoire_facultative(self):
        [office] = self.creer("2026-02-03")
        blaise = Celebration.objects.get(nom__contains="Blaise")
        self.choisir(office, f"c{blaise.pk}")
        page = reverse("office", args=[office.pk])
        self.assertEqual(self.client.get(page).context["liturgie"].nom, blaise.nom)
        blaise.delete()
        self.assertEqual(self.client.get(page).context["liturgie"].nom, "Mardi de la 4e semaine du temps ordinaire")

    def test_serie_anticipee(self):
        offices = self.creer("2026-02-05", repetition="jour", jusqu_au="2026-02-09", anticipee="on")
        self.assertEqual([o.celebration for o in offices], ["", "", "anticipee", "", ""])

    def test_type_sans_choix(self):
        """Une procession suit la célébration du jour ; un choix fait avant reste modifiable."""
        [office] = self.creer("2100-12-24")
        TypeOffice.objects.filter(pk=self.messe.pk).update(choix_celebration=False)
        page = reverse("office", args=[office.pk])
        self.assertIsNone(self.client.get(page).context["choix"])
        self.choisir(office, "nuit")
        self.assertTrue(self.client.get(page).context["choix"])
        office.delete()
        [office] = self.creer("2026-02-07", anticipee="on")
        self.assertEqual(office.celebration, "")


class CalendrierPageTests(Base):
    def setUp(self):
        super().setUp()
        importer()
        self.entrer(self.compte("maitre@exemple.org", modele=MAITRE))

    def test_plus_par_jour_et_elements_cliquables(self):
        page = self.client.get(reverse("calendrier"), {"date": "2027-03-10"})
        self.assertContains(page, reverse("celebration_creer") + "?date=2027-03-10")
        self.assertContains(page, 'class="etendu"')

    def test_accueil_sans_date_en_double(self):
        with patch("planning.views.localdate", return_value=date(2026, 12, 19)):
            self.assertContains(self.client.get(reverse("accueil")), "<h1>Samedi 19 décembre</h1></div>")
        with patch("planning.views.localdate", return_value=date(2026, 12, 20)):
            self.assertContains(self.client.get(reverse("accueil")), "<p>4e dimanche de l&#x27;Avent</p>")

    def test_plus_prerempli(self):
        form = self.client.get(reverse("celebration_creer"), {"date": "2027-03-10"}).context["form"]
        self.assertEqual((form["regle"].value(), form["jour"].value(), form["mois"].value()), ("fixe", 10, 3))

    def test_signet_partage_si_couleurs_differentes(self):
        j = calendrier(date(2027, 3, 10), date(2027, 3, 10))[date(2027, 3, 10)]
        self.assertEqual(j.couleurs, [j.couleur])
        self.assertEqual(j.fond_signet, "")
        c = Celebration(nom="X", couleur="rouge")
        j.couleur, j.preseance, j.facultatives = "vert", 99, [c]
        self.assertEqual(j.couleurs, ["vert", "rouge"])
        self.assertIn("var(--k-vert) 0% 50%", j.fond_signet)


class NatureTests(TestCase):
    def test_dimanches_et_fetes(self):
        jours = calendrier(date(2100, 12, 24), date(2100, 12, 28))
        noms = [nature(j) for j in jours.values()]
        self.assertEqual((noms[0], noms[1]), ("semaine", "solennite"))  # 24 et 25 décembre
        self.assertEqual(nature(calendrier(date(2100, 3, 7), date(2100, 3, 7))[date(2100, 3, 7)]), "dimanche")

    def test_genres_et_regles(self):
        """Jour célébré, nature et saison ; puis une règle « dimanches, solennités et fêtes, sauf Avent et Carême »."""
        importer()
        gloria = BesoinType(jours="fetes", sauf_avent=True, sauf_careme=True)
        attendus = {
            ("2027-06-13", ""): ("dimanche", "ordinaire", True),
            ("2027-06-14", ""): ("semaine", "ordinaire", False),
            ("2027-02-10", ""): ("semaine", "careme", False),  # Cendres
            ("2027-03-13", "anticipee"): ("dimanche", "careme", False),
            ("2027-03-19", ""): ("solennite", "careme", True),  # saint Joseph
            ("2027-03-21", ""): ("dimanche", "sainte", False),  # Rameaux
            ("2027-03-25", "cene"): ("solennite", "sainte", True),
            ("2027-03-26", ""): ("semaine", "sainte", False),
            ("2027-03-27", ""): ("semaine", "sainte", False),
            ("2027-03-27", "veillee"): ("dimanche", "paques", True),
            ("2027-03-28", "veillee"): ("dimanche", "paques", True),  # avant l'aube : pas le lundi
            ("2027-03-31", ""): ("solennite", "octave", True),  # octave de Pâques
            ("2027-04-06", ""): ("semaine", "paques", False),
            ("2027-10-31", "anticipee"): ("solennite", "ordinaire", True),  # veille de la Toussaint
            ("2027-11-02", ""): ("semaine", "defunts", False),
            ("2031-11-02", ""): ("dimanche", "defunts", False),  # pas de Gloria, même un dimanche
            ("2027-11-27", ""): ("semaine", "ordinaire", False),
            ("2027-11-27", "anticipee"): ("dimanche", "avent", False),
            ("2027-11-30", ""): ("fete", "avent", True),  # saint André
            ("2027-12-08", ""): ("solennite", "avent", True),
            ("2027-12-24", ""): ("semaine", "avent", False),
            ("2027-12-24", "nuit"): ("solennite", "noel", True),
            ("2027-12-29", ""): ("fete", "noel", True),  # octave de Noël
        }
        offices = [Office(debut=make_aware(datetime.fromisoformat(f"{jour}T18:00")), celebration=cle) for jour, cle in attendus]
        for cas, genre, attendu in zip(attendus, genres(offices), attendus.values()):
            with self.subTest(cas):
                self.assertEqual((*genre, gloria.prevu(*genre)), attendu)
                self.assertTrue(BesoinType().prevu(*genre))  # sans règle : tous les jours
        self.assertEqual(genres([]), [])
