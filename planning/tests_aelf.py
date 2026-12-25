import json
from datetime import date, datetime, timedelta
from importlib import import_module
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from django.apps import apps
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import make_aware, now

from socle.models import Instance
from socle.tests import Base

from . import aelf
from .acces import creer
from .calendrier_base import importer, lire
from .liturgie import calendrier_annuel, premieres_vepres
from .models import Exterieur, Fonction, Office, TypeOffice

# Textes inventés, au format de l'API : aucun texte d'AELF dans ce dépôt.
INFORMATIONS = {"date": "2027-01-01", "zone": "romain", "ligne1": "Jour inventé", "ligne2": "Fête inventée", "ligne3": ""}


def lecture(genre, contenu, **champs):
    vides = dict.fromkeys(("refrain_psalmique", "ref_refrain", "titre", "ref", "intro_lue", "verset_evangile", "ref_verset"))
    return vides | {"type": genre, "contenu": contenu} | champs


def messes(*noms):
    return {"informations": INFORMATIONS, "messes": [{"nom": n, "lectures": [lecture("lecture_1", f"<p>Texte de : {n}</p>")]} for n in noms]}


VEPRES = {
    "informations": INFORMATIONS,
    "vepres": {
        "introduction": "Début<br />inventé",
        "hymne": {"auteur": "A. Inventé", "editeur": "Maison", "titre": "Hymne imaginaire", "texte": "La la"},
        "antienne_1": "Antienne inventée",
        "psaume_1": {"reference": "151", "texte": '<span class="verse_number">1</span> Ligne <u>une</u>'},
        "antienne_2": None,
        "psaume_2": {"reference": "CANTIQUE (Xy 2)", "texte": "Ligne deux"},
        "te_deum": [],
        "notre_pere": "Notre Père",
    },
}


class NettoyageTests(SimpleTestCase):
    def test_liste_blanche(self):
        for html, attendu in {
            '<p onclick="x()">Un<br />deux</p>': "<p>Un<br>deux</p>",
            '<span class="verse_number">3</span> mot <span style="x">nu</span>': "<sup>3</sup> mot nu",
            "a<script>alert(1)</script><style>b{}</style>z": "az",
            '<img src=x onerror=alert(1)><a href="javascript:x">lien</a>': "lien",
            "&lt;script&gt; &amp; « é »": "&lt;script&gt; &amp; « é »",
            "</div><p><strong>ouvert": "<p><strong>ouvert</strong></p>",
            "<p><u>croisé</p></u>": "<p><u>croisé</u></p>",
        }.items():
            with self.subTest(html):
                self.assertEqual(aelf.nettoyer(html), attendu)
        self.assertEqual([aelf.nettoyer(None), aelf.nettoyer([])], ["", ""])


@override_settings(AELF_COUPE=False)
class ClientTests(SimpleTestCase):
    def lire(self, **reponse):
        with patch.object(aelf, "ouvrir", **reponse) as ouvrir:
            try:
                return aelf.lire("messes", date(2027, 1, 2), "france")
            finally:
                self.appel = ouvrir.call_args

    def test_adresse_et_entetes(self):
        self.assertEqual(self.lire(return_value=BytesIO(b'{"messes": []}')), {"messes": []})
        requete = self.appel.args[0]
        self.assertEqual(requete.full_url, "https://api.aelf.org/v1/messes/2027-01-02/france")
        self.assertEqual(requete.headers, {"User-agent": "liturgical-music-planner"})
        self.assertEqual(self.appel.kwargs, {"timeout": aelf.DELAI})

    def test_erreurs(self):
        def http(code):
            return HTTPError("https://api.aelf.org/", code, "", {}, BytesIO(b"<!DOCTYPE HTML>"))

        with self.assertRaises(aelf.Absent):
            self.lire(side_effect=http(404))
        for erreur in (http(302), http(403), http(500), TimeoutError(), ConnectionResetError()):
            with self.subTest(erreur), self.assertRaises(aelf.Injoignable) as leve:
                self.lire(side_effect=erreur)
            self.assertNotIsInstance(leve.exception, aelf.Absent)
        for corps in (b"<!DOCTYPE HTML>", b"[]", b"\xff", b'"' + b"a" * aelf.TAILLE_MAX + b'"'):
            with self.subTest(corps[:20]), self.assertRaises(aelf.Injoignable):
                self.lire(return_value=BytesIO(corps))

    def test_delai_total(self):
        with patch.object(aelf, "monotonic", side_effect=[0, aelf.DELAI + 1]), self.assertRaises(aelf.Injoignable):
            self.lire(return_value=BytesIO(b"{}"))

    def test_aucune_redirection_suivie(self):
        self.assertIsNone(aelf._SansRedirection().redirect_request(None, None, 302, "", {}, "https://exemple.org/"))

    def test_coupe_en_demonstration_et_dans_les_tests(self):
        for reglage in ({"DEMO": True}, {"AELF_COUPE": True}):
            with self.subTest(reglage), override_settings(**reglage), self.assertRaises(aelf.Coupe):
                self.lire(return_value=BytesIO(b"{}"))
            self.assertIsNone(self.appel)


class DeductionTests(TestCase):
    def deduire(self, jour, heure, cle=""):
        """Date déduite, puis messe attendue à cette date."""
        jour = date.fromisoformat(jour)
        annee = calendrier_annuel(jour.year, lire())
        j, demain = annee[jour], annee[jour + timedelta(days=1)]
        choisie = aelf.jour_deduit(heure, cle, j, demain)
        return choisie and str(choisie), choisie and aelf.messe_deduite(heure, cle, j, demain, choisie)

    def test_jour_et_messe(self):
        for demande, attendu in {
            ("2027-06-12", 10): ("2027-06-12", "jour"),  # samedi matin
            ("2027-06-12", 18): ("2027-06-13", "veille"),  # samedi soir : dimanche
            ("2027-06-12", 10, "anticipee"): ("2027-06-13", "veille"),
            ("2027-06-13", 18): ("2027-06-13", "jour"),
            ("2027-06-15", 18): ("2027-06-15", "jour"),
            ("2026-08-15", 18): (None, None),  # Assomption un samedi soir : ce jour ou dimanche
            ("2026-08-15", 18, "anticipee"): ("2026-08-16", "veille"),
            ("2026-12-24", 9): ("2026-12-24", "jour"),
            ("2026-12-24", 18): ("2026-12-25", None),  # veille au soir ou nuit
            ("2026-12-24", 18, "anticipee"): ("2026-12-25", "veille"),
            ("2026-12-24", 18, "nuit"): ("2026-12-25", "nuit"),
            ("2026-12-24", 23): ("2026-12-25", "nuit"),
            ("2026-12-25", 0): ("2026-12-25", "nuit"),
            ("2026-12-25", 7): ("2026-12-25", "aurore"),
            ("2026-12-25", 10): ("2026-12-25", "jour"),
            ("2026-12-25", 10, "aurore"): ("2026-12-25", "aurore"),
            ("2027-03-25", 10): ("2027-03-25", "chrismale"),
            ("2027-03-25", 19): ("2027-03-25", "cene"),
            ("2027-03-25", 19, "chrismale"): ("2027-03-25", "chrismale"),
            ("2027-03-27", 21): ("2027-03-28", "veillee"),
            ("2027-03-28", 5): ("2027-03-28", "veillee"),
            ("2027-03-28", 10): ("2027-03-28", "jour"),
        }.items():
            with self.subTest(demande):
                self.assertEqual(self.deduire(*demande), attendu)

    def test_premieres_vepres(self):
        """Seulement la veille d'un dimanche ou d'une solennité, si le jour même n'est pas de rang égal ou plus haut."""
        for jour, attendu in {
            "2026-12-26": True,  # saint Étienne, avant la Sainte Famille
            "2027-06-12": True,  # samedi ordinaire
            "2026-12-24": True,
            "2026-08-14": True,
            "2026-08-16": False,  # un dimanche, avant un jour ordinaire
            "2026-04-11": True,  # octave de Pâques, avant le deuxième dimanche
            "2026-08-15": False,  # Assomption, avant un dimanche ordinaire
            "2025-11-01": False,  # Toussaint, avant les défunts un dimanche
            "2026-08-05": False,  # avant une fête en semaine
            "2026-11-29": False,  # avant une fête d'apôtre
            "2026-02-17": False,  # avant les Cendres
            "2026-04-01": False,  # avant le Jeudi saint
            "2026-04-04": False,  # Samedi saint
        }.items():
            with self.subTest(jour):
                jour = date.fromisoformat(jour)
                annee = calendrier_annuel(jour.year, lire())
                self.assertIs(premieres_vepres(annee[jour], annee[jour + timedelta(days=1)]), attendu)

    def test_choisir_la_messe(self):
        noel = ["Messe de la veille au soir", "Messe de la nuit", "Messe de l'aurore", "MESSE DU JOUR"]
        rameaux = ["Procession des Rameaux", "Messe de la Passion"]
        paques = ["Veillée Pascale", "Messe du jour de Pâques"]
        for noms, voulue, rang in [
            (noel, "veille", 0), (noel, "nuit", 1), (noel, "aurore", 2), (noel, "jour", 3), (noel, None, None),
            (rameaux, "jour", 1), (rameaux, "veille", 1), (paques, "veillee", 0), (paques, "jour", 1), (paques, "nuit", None),
            (["Messe du matin"], None, 0), (["Inconnue", "Autre"], "jour", None), ([], "jour", None),
        ]:  # fmt: skip
            with self.subTest(noms=noms, voulue=voulue):
                self.assertEqual(aelf.choisir(noms, voulue), rang)


class LecturesTests(Base):
    def setUp(self):
        super().setUp()
        self.messe = TypeOffice.objects.get(nom="Messe")
        self.entrer(self.compte("ana@exemple.org", "voir_planning"))

    def office(self, *quand, **champs):
        debut = make_aware(datetime(*quand))
        champs = {"type": self.messe, "publie": True} | champs
        self.objet = Office.objects.create(debut=debut, fin=debut + timedelta(hours=1), **champs)
        return reverse("office_lectures", args=[self.objet.pk])

    def ouvrir(self, url, donnees, **parametres):
        self.appels = []

        def repondre(*args):
            self.appels.append(args)
            if isinstance(donnees, Exception):
                raise donnees
            return json.loads(json.dumps(donnees))

        with patch.object(aelf, "lire", side_effect=repondre):
            return self.client.get(url, parametres)

    def test_messe_anticipee_du_samedi_soir(self):
        """À 18 h en heure locale ; choix du jour modifiable."""
        Instance.objects.update(zone_aelf="belgique")
        url = self.office(2027, 6, 12, 18)
        reponse = self.ouvrir(url, messes("Messe du jour"))
        self.assertEqual(self.appels, [("messes", date(2027, 6, 13), "belgique")])
        self.assertContains(reponse, "<p>Texte de : Messe du jour</p>", html=True)
        self.assertContains(reponse, "Textes liturgiques © AELF, Paris")
        self.assertIn("no-store", reponse["Cache-Control"])
        self.ouvrir(url, messes("Messe du jour"), day="2027-06-12")
        self.assertEqual(self.appels[0][1], date(2027, 6, 12))
        self.ouvrir(url, messes("Messe du jour"), day="2020-01-01")  # hors des jours proposés : ignoré
        self.assertEqual(self.appels[0][1], date(2027, 6, 13))

    def test_minuit_en_heure_locale(self):
        self.ouvrir(self.office(2026, 12, 25, 0, 30), messes("Messe de la nuit", "Messe du jour"))
        self.assertEqual(self.appels[0][1], date(2026, 12, 25))

    def test_plusieurs_messes(self):
        url = self.office(2026, 12, 24, 18)
        noel = messes("Messe de la veille au soir", "Messe de la nuit", "Messe du jour")
        reponse = self.ouvrir(url, noel)
        self.assertContains(reponse, "Plusieurs messes sont possibles")
        self.assertNotContains(reponse, "Texte de :")
        self.assertContains(self.ouvrir(url, noel, day="2026-12-25", mass="1"), "Texte de : Messe de la nuit")
        self.assertContains(self.ouvrir(url, noel, mass="99"), "Plusieurs messes sont possibles")
        self.objet.celebration = "nuit"
        self.objet.save()
        self.assertContains(self.ouvrir(url, noel), "Texte de : Messe de la nuit")

    def test_jour_incertain_sans_appel(self):
        importer()
        reponse = self.ouvrir(self.office(2026, 8, 15, 18), messes("Messe du jour"))
        self.assertContains(reponse, "Plusieurs jours sont possibles")
        self.assertEqual(self.appels, [])

    def test_vepres(self):
        self.messe.office_aelf = "vepres"
        self.messe.save()
        reponse = self.ouvrir(self.office(2027, 6, 12, 18), VEPRES)
        self.assertEqual(self.appels[0][:2], ("vepres", date(2027, 6, 12)))  # premières vêpres : à la date de la veille
        for texte in ("Début<br>inventé", "<sup>1</sup> Ligne <u>une</u>", "Hymne imaginaire", "A. Inventé, Maison", "Cantique (Xy 2)", "Notre Père"):
            self.assertContains(reponse, texte)
        self.assertEqual([s["titre"] for s in reponse.context["sections"]][2:4], ["Antienne", "Psaume"])

    def test_titre_des_premieres_vepres(self):
        importer()
        self.messe.office_aelf = "vepres"
        self.messe.save()
        url = self.office(2026, 12, 26, 18)
        reponse = self.ouvrir(url, VEPRES)
        self.assertContains(reponse, "Premières vêpres : La Sainte Famille")
        self.assertNotContains(reponse, "Fête inventée")
        for url, choix in ((url, {"day": "2026-12-27"}), (self.office(2027, 6, 15, 18), {})):  # le lendemain, puis un mardi
            reponse = self.ouvrir(url, VEPRES, **choix)
            self.assertContains(reponse, "Fête inventée")
            self.assertNotContains(reponse, "Premières vêpres")

    def test_formes_au_choix(self):
        donnees = messes("Messe du jour")
        donnees["messes"][0]["lectures"] = [
            lecture("psaume", "a", refrain_psalmique="<p>Refrain inventé</p>"),
            lecture("evangile", "b", titre="<b>Titre</b> & suite", ref="Xy 1"),
            lecture("evangile", "c"),
        ]
        reponse = self.ouvrir(self.office(2027, 6, 13, 10), donnees)
        self.assertEqual([s["titre"] for s in reponse.context["sections"]], ["Psaume", "Évangile", "Évangile, au choix"])
        self.assertContains(reponse, "Titre &amp; suite")
        self.assertContains(reponse, "<p>Refrain inventé</p>")

    def test_erreurs_et_format_inattendu(self):
        url = self.office(2027, 6, 13, 10)
        self.assertContains(self.ouvrir(url, aelf.Absent()), "dix mois")
        for donnees in (aelf.Injoignable(), {}, {"messes": None}, {"messes": ["x"]}, {"informations": [1], "messes": []}):
            with self.subTest(donnees):
                self.assertContains(self.ouvrir(url, donnees), "Réessayez dans quelques minutes")
        self.assertContains(self.ouvrir(url, messes()), "pas de lectures pour cette date")
        self.assertContains(self.client.get(url), "démonstration")  # aucun appel pendant les tests

    def test_acces(self):
        url = self.office(2027, 6, 13, 10)
        bouton = f'href="{url}"'
        self.assertContains(self.client.get(reverse("office", args=[self.objet.pk])), bouton)
        TypeOffice.objects.update(office_aelf="")
        self.assertNotContains(self.client.get(reverse("office", args=[self.objet.pk])), bouton)
        self.assertEqual(self.client.get(url).status_code, 404)
        TypeOffice.objects.update(office_aelf="messes")
        self.entrer(self.compte("bob@exemple.org"))  # ni droit sur le planning, ni affecté
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        self.assertIn(reverse("connexion"), self.client.get(url)["Location"])

    def test_references_seules_sans_les_textes(self):
        self.assertEqual(aelf.references({"erreur": "x"}), "")
        sections = aelf.sections_messe({"lectures": [
            lecture("lecture_1", "<p>Texte secret</p>", titre="Titre secret", ref="Xy 1, 1-3"),
            lecture("psaume", "Verset caché", refrain_psalmique="Refrain caché", ref="Ps 151"),
            lecture("sequence", "Séquence secrète"),
        ]})  # fmt: skip
        self.assertEqual(aelf.references({"sections": sections}), "1re lecture : Xy 1, 1-3\nPsaume : Ps 151")
        self.assertEqual(aelf.references({"sections": aelf.sections_heure(VEPRES["vepres"])}), "Psaume : 151\nCantique (Xy 2)")

    def test_reprendre_ces_references(self):
        donnees = messes("Messe du jour")
        donnees["messes"][0]["lectures"][0]["ref"] = "Xy 1"
        url, bouton = self.office(2027, 6, 13, 10), "Mettre ces références"
        self.assertNotContains(self.ouvrir(url, donnees), bouton)
        self.entrer(self.compte("chef@exemple.org", "voir_planning", "composer_programmes"))
        self.assertContains(self.ouvrir(url, donnees), bouton)

    def test_jamais_par_un_lien_prive(self):
        url = self.office(*(now() + timedelta(days=3)).timetuple()[:4])
        self.entrer(self.compte("chef@exemple.org", "voir_planning", "composer_programmes"))
        self.assertContains(self.client.get(reverse("office", args=[self.objet.pk])), f'href="{url}"', count=1)
        self.client.logout()
        fonction = Fonction.objects.first()
        Fonction.objects.filter(pk=fonction.pk).update(compose=True)
        exterieur = Exterieur.objects.create(nom="Passage")
        self.objet.poste_set.create(fonction=fonction, exterieur=exterieur)
        jeton = creer("exterieur", exterieur=exterieur)
        for page in (reverse("acces", args=[jeton]), reverse("programme_composer_lien", args=[jeton, self.objet.pk])):
            with self.subTest(page):
                self.assertNotContains(self.client.get(page), url)

    def test_types_reconnus_a_la_mise_a_jour(self):
        self.assertEqual(self.messe.office_aelf, "messes")  # à l'installation
        TypeOffice.objects.all().delete()
        attendus = {
            "Messe": "messes", "Messes de semaine": "messes", "VÊPRES solennelles": "vepres", "Office des lectures": "lectures",
            "None": "none", "Complies": "complies", "Messager": "", "Procession": "", "Nonette": "", "Répétition de messe": "",
        }  # fmt: skip
        TypeOffice.objects.bulk_create(TypeOffice(nom=nom) for nom in attendus)
        import_module("planning.migrations.0025_office_aelf").remplir(apps, None)
        self.assertEqual(dict(TypeOffice.objects.values_list("nom", "office_aelf")), attendus)
