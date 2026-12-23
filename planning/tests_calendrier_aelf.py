from datetime import date, datetime, timedelta
from datetime import timezone as fuseau
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils.timezone import localdate, now

from socle.apps import MAITRE
from socle.models import Instance, Journal
from socle.tests import Base

from . import aelf, calendrier_aelf
from .calendrier_base import importer, modifiee
from .liturgie import calendrier
from .models import Celebration, ImportAelf, JourAelf, Office, TypeOffice

Rang, Etat = Celebration.Rang, JourAelf.Etat


def reponse(couleur="vert", jour="de la férie", fete="de la férie", degre="", ligne3=""):
    """Même forme que le point « informations » d'AELF."""
    return {"informations": {"couleur": couleur, "jour_liturgique_nom": jour, "fete": fete, "degre": degre, "ligne3": ligne3}}


FERIE = reponse()


def memoire(nom, couleur="blanc"):
    return reponse(couleur, fete=nom, ligne3="Mémoire")


class InterpreterTests(SimpleTestCase):
    def test_formes_connues(self):
        for donnees, attendu in (
            (FERIE, ("", "", "vert")),
            (reponse(fete="S. Hilaire, évêque", ligne3="Mémoire facultative"), ("", "", "vert")),
            (memoire("S.Pie X, pape"), ("Saint Pie X, pape", Rang.MEMOIRE, "blanc")),
            (reponse("rouge", fete="Mémoire"), ("", Rang.MEMOIRE, "rouge")),
            (reponse("rouge", "Saints Pierre et Paul, Apôtres (dimanche)", "Solennité"), ("Saints Pierre et Paul, Apôtres", Rang.SOLENNITE, "rouge")),
            (reponse("blanc", "Transfiguration", "Fête", "Fête du Seigneur"), ("Transfiguration", Rang.FETE_SEIGNEUR, "blanc")),
            (reponse("rouge", "S. Luc, évangéliste", "Fête", None), ("Saint Luc, évangéliste", Rang.FETE, "rouge")),
            (reponse("violet", "Commémoration de tous les fidèles défunts, on peut choisir…", ""), ("Commémoration de tous les fidèles défunts", Rang.DEFUNTS, "violet")),
        ):
            with self.subTest(attendu):
                self.assertEqual(calendrier_aelf.interpreter(donnees), attendu)

    def test_formes_inconnues(self):
        for donnees in ({}, {"informations": None}, {"informations": []}, reponse("<b>bleu</b>"), reponse(None)):
            with self.subTest(donnees):
                self.assertIsNone(calendrier_aelf.interpreter(donnees))


class ComparaisonTests(Base):
    MARDI = date(2027, 6, 8)  # sans fête dans le calendrier de base

    def setUp(self):
        super().setUp()
        importer()

    def noter(self, jour, donnees):
        self.assertTrue(calendrier_aelf.noter(jour, "france", donnees))
        return JourAelf.objects.filter(etat=Etat.ATTENTE, date=jour).first()

    def jour(self, jour):
        j = calendrier(jour, jour)[jour]
        return j.nom, j.couleur, j.celebration.rang if j.celebration else ""

    def valider(self):
        calendrier_aelf.appliquer(list(JourAelf.objects.filter(etat=Etat.ATTENTE)))

    def test_identique_rien_a_valider(self):
        for jour, donnees in (
            (self.MARDI, FERIE),
            (date(2027, 6, 11), reponse("rouge", fete="Mémoire")),  # saint Barnabé, sans son nom
            (date(2027, 1, 26), memoire("S. Thimothée et S. Tite, évêques")),
            (date(2027, 3, 7), reponse("violet", "4ème Dimanche de Carême, de Lætare", "")),  # rose
            (date(2027, 3, 30), reponse("blanc", "Mardi  dans l'Octave de Pâques", "", "Solennité du Seigneur")),
            (date(2027, 4, 5), reponse("blanc", "Annonciation du Seigneur", "Solennité", "Solennité du Seigneur")),  # reportée
        ):
            with self.subTest(jour):
                avant = self.jour(jour)
                self.assertIsNone(self.noter(jour, donnees))
                self.assertEqual(self.jour(jour), avant)

    def test_aelf_gagne_seulement_apres_accord(self):
        avant = self.jour(self.MARDI)
        self.noter(self.MARDI, memoire("Ste Exemple, vierge"))
        self.assertEqual(self.jour(self.MARDI), avant)
        self.valider()
        self.assertEqual(self.jour(self.MARDI), ("Sainte Exemple, vierge", "blanc", Rang.MEMOIRE))
        # AELF se corrige : la valeur acceptée reste affichée jusqu'au nouvel accord.
        self.noter(self.MARDI, FERIE)
        self.assertEqual(self.jour(self.MARDI)[0], "Sainte Exemple, vierge")
        self.valider()
        self.assertEqual(self.jour(self.MARDI), avant)

    def test_cles_et_choix_des_offices_gardes(self):
        avant = {c.pk: (c.cle, c.nom, c.rang) for c in Celebration.objects.all()}
        hilaire = Celebration.objects.get(nom__startswith="Saint Hilaire")
        jour = date(2027, 1, 13)
        debut = datetime(2027, 1, 13, 11, tzinfo=fuseau.utc)
        office = Office.objects.create(
            type=TypeOffice.objects.first(), debut=debut, fin=debut + timedelta(hours=1), celebration=f"c{hilaire.pk}"
        )
        self.noter(jour, memoire("S. Hilaire, évêque"))
        self.valider()
        self.assertEqual(self.jour(jour), (hilaire.nom, "blanc", Rang.MEMOIRE))
        self.assertEqual(calendrier(jour, jour)[jour].celebration.pk, hilaire.pk)
        self.noter(date(2027, 1, 14), memoire("S. Autre"))
        self.valider()
        self.assertEqual({c.pk: (c.cle, c.nom, c.rang) for c in Celebration.objects.all()}, avant)
        office.refresh_from_db()
        self.assertEqual(office.celebration, f"c{hilaire.pk}")

    def test_memoire_ecartee_reste_au_choix(self):
        jour = date(2027, 1, 28)  # saint Thomas d'Aquin
        thomas = calendrier(jour, jour)[jour].celebration
        self.noter(jour, FERIE)
        self.valider()
        j = calendrier(jour, jour)[jour]
        self.assertIsNone(j.celebration)
        self.assertEqual(j.facultatives, [thomas])

    def test_ajouts_modifications_et_suppressions_gardes(self):
        ajout = Celebration.objects.create(nom="Dédicace", rang=Rang.FETE, jour=8, mois=6)
        Celebration.objects.filter(nom__startswith="Saint Antoine, abbé").update(couleur="rouge")
        antoine = date(2028, 1, 17)
        Celebration.objects.filter(nom__startswith="Saint Jean Bosco").update(jour=30)
        bosco = date(2028, 1, 31)
        Celebration.objects.filter(nom__startswith="Sainte Agnès").delete()
        agnes = date(2027, 1, 21)
        for jour, donnees in (
            (self.MARDI, reponse("blanc", "S. Untel", "Solennité")),
            (antoine, memoire("S. Antoine, abbé")),
            (bosco, memoire("S. Jean Bosco, prêtre")),
            (agnes, memoire("Ste Agnès, vierge", "rouge")),
        ):
            with self.subTest(jour):
                avant = self.jour(jour)
                self.assertIsNone(self.noter(jour, donnees))
                self.assertEqual(self.jour(jour), avant)
        self.assertTrue(modifiee(ajout))

    def test_changement_a_la_main_apres_l_import(self):
        self.noter(self.MARDI, memoire("Ste Exemple, vierge"))
        self.valider()
        Celebration.objects.create(nom="Notre patron", rang=Rang.SOLENNITE, jour=8, mois=6)
        self.assertEqual(self.jour(self.MARDI)[0], "Notre patron")

    def test_protection_retiree_remet_en_attente(self):
        avant = self.jour(self.MARDI)
        ajout = Celebration.objects.create(nom="Notre patron", rang=Rang.SOLENNITE, jour=8, mois=6)
        self.assertIsNone(self.noter(self.MARDI, memoire("Ste Exemple, vierge")))
        calendrier_aelf.trier()
        etats = lambda: list(JourAelf.objects.values_list("etat", flat=True))  # noqa: E731
        self.assertEqual(etats(), [Etat.GARDE])
        ajout.delete()
        self.assertEqual(self.jour(self.MARDI), avant)  # rien d'AELF sans accord
        calendrier_aelf.trier()
        self.assertEqual((etats(), self.jour(self.MARDI)), ([Etat.ATTENTE], avant))
        self.valider()
        self.assertEqual(self.jour(self.MARDI)[0], "Sainte Exemple, vierge")

    def test_solennite_reportee_par_un_ajout(self):
        Celebration.objects.create(nom="Notre patron", rang=Rang.SOLENNITE, regle="paques", decalage=88)  # le 24 juin
        reportee = next(j for j in (date(2027, 6, 23), date(2027, 6, 25)) if "Baptiste" in self.jour(j)[0])
        self.noter(reportee, FERIE)
        self.assertIn("Baptiste", self.jour(reportee)[0])


@override_settings(AELF_COUPE=False)
class LectureTests(Base):
    def setUp(self):
        super().setUp()
        importer()
        attente = patch.object(calendrier_aelf, "sleep")
        self.sleep = attente.start()
        self.addCleanup(attente.stop)

    def lire(self, repondre):
        with patch.object(aelf, "lire", side_effect=repondre) as lire:
            call_command("import_calendar")
        return [appel.args[1] for appel in lire.call_args_list]

    def test_reprise_apres_erreur_et_appels_espaces(self):
        Instance.objects.update(aelf_auto=False, zone_aelf="belgique")
        debut = date(2027, 6, 7)
        calendrier_aelf.demander(debut, debut + timedelta(days=4))
        panne = debut + timedelta(days=2)

        def en_panne(point, jour, zone):
            self.assertEqual((point, zone), ("informations", "belgique"))
            if jour == panne:
                raise aelf.Injoignable
            return FERIE

        self.assertEqual(self.lire(en_panne), [debut, debut + timedelta(days=1), panne, panne, panne])
        self.assertEqual(self.sleep.call_args_list.count(((calendrier_aelf.PAUSE,),)), 2)
        self.assertTrue(ImportAelf.objects.get().erreur_le)
        self.assertEqual(self.lire(lambda *a: FERIE), [debut + timedelta(days=n) for n in (2, 3, 4)])
        suivi = ImportAelf.objects.get()
        self.assertEqual((suivi.debut, suivi.erreur_le, suivi.battement), (None, None, None))
        self.assertEqual(self.lire(lambda *a: FERIE), [])

    def test_hors_horizon_le_calcul_reste(self):
        Instance.objects.update(aelf_auto=False)
        debut = date(2027, 6, 7)
        avant = calendrier(debut, debut + timedelta(days=30))
        calendrier_aelf.demander(debut, debut + timedelta(days=30))

        def publier(point, jour, zone):
            if jour > debut:
                raise aelf.Absent
            return FERIE

        self.assertEqual(len(self.lire(publier)), 1 + calendrier_aelf.ABSENTS)
        self.assertEqual(ImportAelf.objects.get().absents, 30)
        self.assertEqual(calendrier(debut, debut + timedelta(days=30)), avant)

    def test_automatique_une_fois_par_jour_sans_rien_changer(self):
        fin = localdate() + timedelta(days=5)
        avant = calendrier(localdate(), fin)

        def publier(point, jour, zone):
            if jour > fin:
                raise aelf.Absent
            return reponse("noir")

        self.assertEqual(len(self.lire(publier)), 6 + calendrier_aelf.ABSENTS)
        self.assertEqual(self.lire(publier), [])
        self.assertEqual(calendrier(localdate(), fin), avant)
        self.assertEqual(JourAelf.objects.filter(etat=Etat.ATTENTE).count(), 6)
        # Le lendemain : seulement les dates nouvelles, même ignorées.
        calendrier_aelf.ecarter(JourAelf.objects.filter(etat=Etat.ATTENTE))
        ImportAelf.objects.update(auto_le=localdate() - timedelta(days=1))
        self.assertEqual(self.lire(publier), [fin + timedelta(days=n) for n in (1, 2, 3)])

    def test_jamais_lance(self):
        self.assertTrue(calendrier_aelf.est_du())
        for reglages in ({"DEMO": True}, {"AELF_COUPE": True}):
            with self.subTest(reglages), override_settings(**reglages):
                self.assertFalse(calendrier_aelf.est_du())
        ImportAelf.objects.update(battement=now())  # une lecture tourne déjà
        self.assertFalse(calendrier_aelf.est_du())
        ImportAelf.objects.update(battement=now() - timedelta(minutes=5))
        self.assertTrue(calendrier_aelf.est_du())
        Instance.objects.update(aelf_auto=False)
        self.assertFalse(calendrier_aelf.est_du())
        Instance.objects.update(aelf_auto=True)
        Celebration.objects.all().delete()
        self.assertFalse(calendrier_aelf.est_du())


class PagesTests(Base):
    def setUp(self):
        super().setUp()
        self.entrer(self.compte("m@exemple.org", modele=MAITRE))
        self.url = reverse("calendrier_importer")

    def test_bandeau(self):
        bandeau = "Calendrier liturgique : "
        self.assertContains(self.client.get(reverse("absences")), bandeau)
        self.assertRedirects(self.client.post(self.url, {"action": "ignorer", "bandeau": 1}), reverse("accueil"))
        self.assertNotContains(self.client.get(reverse("absences")), bandeau)
        ImportAelf.objects.update(base_vue="ancien jeu de base")
        self.assertContains(self.client.get(reverse("absences")), bandeau)
        self.client.post(self.url)
        self.assertNotContains(self.client.get(reverse("absences")), bandeau)
        calendrier_aelf.noter(date(2027, 6, 8), "france", memoire("Ste Exemple, vierge"))
        self.assertContains(self.client.get(reverse("absences")), bandeau)
        self.assertRedirects(self.client.post(self.url, {"action": "ignorer"}), self.url)
        self.assertNotContains(self.client.get(reverse("absences")), bandeau)
        ImportAelf.objects.update(base_vue="")
        self.entrer(self.compte("ana@exemple.org"))
        self.assertNotContains(self.client.get(reverse("absences")), bandeau)

    def test_bandeau_selon_la_protection(self):
        importer()
        calendrier_aelf.base_vue()
        calendrier_aelf.noter(date(2027, 6, 8), "france", memoire("Ste Exemple, vierge"))
        self.assertEqual(calendrier_aelf.rappel(), "aelf")
        self.client.post(reverse("celebration_creer"), {"nom": "Notre patron", "rang": "solennite", "couleur": "blanc", "regle": "fixe", "jour": 8, "mois": 6})
        ajout = Celebration.objects.get(nom="Notre patron")
        self.assertEqual(calendrier_aelf.rappel(), "")
        with patch.object(calendrier_aelf, "localdate", return_value=date(2027, 1, 1)):
            self.assertContains(self.client.get(self.url), "Gardés tels quels")
        self.client.post(reverse("celebration_supprimer", args=[ajout.pk]))
        self.assertEqual(calendrier_aelf.rappel(), "aelf")

    def test_import_de_la_base_au_choix(self):
        importer()
        Celebration.objects.filter(nom__in=["Saint Yves, prêtre", "Saint Louis"]).delete()
        self.assertContains(self.client.get(self.url), "Saint Yves, prêtre")
        self.client.post(self.url, {"action": "importer", "choix": 1, "cle": ["saint-louis"]})
        self.assertTrue(Celebration.objects.filter(nom="Saint Louis").exists())
        self.assertFalse(Celebration.objects.filter(nom="Saint Yves, prêtre").exists())

    def test_apercu_puis_application(self):
        importer()
        mardi, mercredi = date(2027, 6, 8), date(2027, 6, 16)
        calendrier_aelf.noter(mardi, "france", memoire("Ste Exemple, vierge"))
        calendrier_aelf.noter(mercredi, "france", memoire("S. Second"))
        page = self.client.get(self.url)
        self.assertContains(page, "Sainte Exemple, vierge")
        un, deux = (x.pk for x, *_ in page.context["differences"])
        self.client.post(self.url, {"action": "appliquer", "montre": [un, deux, "x"], "jour": [un]})
        self.assertEqual(dict(JourAelf.objects.values_list("date", "etat")), {mardi: Etat.APPLIQUE, mercredi: Etat.ECARTE})
        self.assertTrue(Journal.objects.filter(action="Calendrier d'AELF appliqué").exists())
        for vue in ("week", "month", "year"):
            self.assertContains(self.client.get(reverse("calendrier"), {"view": vue, "date": "2027-06-08"}), "Sainte Exemple, vierge")
        self.assertEqual(self.client.get(reverse("calendrier_liste"), {"year": 2027}).status_code, 200)
        # Une modification faite à la main ensuite est signalée comme gardée.
        Celebration.objects.create(nom="Notre patron", rang=Rang.SOLENNITE, jour=8, mois=6)
        with patch.object(calendrier_aelf, "localdate", return_value=date(2027, 1, 1)):
            self.assertContains(self.client.get(self.url), "Gardés tels quels")
        self.client.post(self.url, {"action": "retirer"})
        self.assertFalse(JourAelf.objects.filter(etat=Etat.APPLIQUE).exists())

    def test_demande_de_periode(self):
        champs = {"action": "importer", "debut": "2027-01-01", "fin": "2027-12-31"}
        with patch.object(calendrier_aelf.subprocess, "Popen") as popen, self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(self.url, champs), self.url)
            self.assertContains(self.client.post(self.url, champs | {"fin": "2030-01-01"}), "un an plus tard")
        popen.assert_not_called()  # AELF coupé pendant les tests
        page = self.client.get(self.url)
        self.assertContains(page, "0 jours lus sur 365")
        self.assertNotContains(page, "Mettre à jour le calendrier")  # une lecture à la fois
        with override_settings(AELF_COUPE=False), patch.object(calendrier_aelf.subprocess, "Popen") as popen:
            calendrier_aelf.lancer_si_du()
        self.assertEqual(popen.call_args.args[0][-1], "import_calendar")

    def test_un_seul_bouton_base_puis_aelf(self):
        with override_settings(AELF_COUPE=False), patch.object(calendrier_aelf.subprocess, "Popen") as popen, self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(self.url, {"action": "importer"}), self.url)
        # Le passage périodique (`rappels`) peut la lancer aussi : `battement` n'en laisse lire qu'une.
        self.assertEqual({a.args[0][-1] for a in popen.call_args_list}, {"import_calendar"})
        self.assertTrue(Celebration.objects.exists())
        suivi = ImportAelf.objects.get()
        self.assertEqual((suivi.debut, suivi.fin), (localdate(), localdate() + timedelta(days=365)))

    def test_barre_de_progression(self):
        importer()
        htmx = {"HX-Request": "true"}
        jour = localdate()
        calendrier_aelf.demander(jour, jour + timedelta(days=3))
        calendrier_aelf.noter(jour, "france", FERIE)
        barre = self.client.get(self.url, headers=htmx)
        self.assertContains(barre, 'max="4" value="1"')
        self.assertContains(barre, "25 %")
        self.assertNotContains(barre, "<html")
        # AELF en panne : la barre s'arrête, la page le dit.
        ImportAelf.objects.update(erreur_le=now())
        self.assertEqual(self.client.get(self.url, headers=htmx)["HX-Refresh"], "true")
        self.assertContains(self.client.get(self.url), "AELF n'a pas répondu")
        ImportAelf.objects.update(debut=None, fin=None, erreur_le=None)
        self.assertEqual(self.client.get(self.url, headers=htmx)["HX-Refresh"], "true")
        self.assertContains(self.client.get(self.url), "Calendrier d'AELF lu.")

    @override_settings(DEMO=True)
    def test_demonstration_sans_attente(self):
        calendrier_aelf.demander(localdate(), localdate())
        self.assertFalse(calendrier_aelf.etat()["lecture"])
