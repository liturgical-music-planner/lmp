import re
import shutil
import subprocess
from datetime import date
from gettext import GNUTranslations
from io import BytesIO
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.translation import gettext, override, pgettext, trans_real
from fontTools.ttLib import TTFont

from planning import calendrier_aelf, calendrier_base, noms
from planning.apps import FONCTIONS
from planning.liturgie import annees, calendrier, noms_du_jour
from planning.models import Celebration, Fonction, TypeOffice
from repertoire.apps import MOMENTS
from repertoire.models import Moment

from . import langues
from .apps import MODELES
from .droits import journaliser
from .models import Instance, Journal, Notification, Utilisateur
from .tests import Base

VARIABLES = re.compile(r"%\(\w+\)[sd]|%[sd]|\{\w*\}")


class CataloguesTests(SimpleTestCase):
    """Fichiers .po : ils compilent, et gardent les variables du texte français."""

    def catalogues(self):
        for code in langues.CODES:
            if code != settings.LANGUAGE_CODE:
                yield code, settings.LOCALE_PATHS[0] / code / "LC_MESSAGES" / "django.po"

    def test_compilent_avec_les_memes_variables(self):
        for code, fichier in self.catalogues():
            with self.subTest(code):
                fait = subprocess.run([shutil.which("msgfmt"), "--check", "-o", "-", fichier], capture_output=True)
                self.assertEqual(fait.returncode, 0, fait.stderr.decode())
                for cle, traduit in GNUTranslations(BytesIO(fait.stdout))._catalog.items():
                    texte, rang = cle if isinstance(cle, tuple) else (cle, None)
                    if texte:
                        attendues, trouvees = (sorted(VARIABLES.findall(t)) for t in (texte.split("\x04")[-1], traduit))
                        if rang is None:
                            self.assertEqual(attendues, trouvees, texte)
                        elif attendues:  # sans variable au singulier, celles du pluriel : msgfmt --check les contrôle
                            self.assertLessEqual(set(trouvees), set(attendues), texte)

    def test_noms_de_depart_distincts(self):
        """Deux noms traduits pareil se confondraient à l'installation, ou dans un sommaire de recueil."""
        for code in langues.CODES:
            with self.subTest(code), override(code):
                for contexte, liste in ((langues.MODELE, MODELES), (langues.FONCTION, FONCTIONS), (langues.MOMENT, MOMENTS)):
                    self.assertEqual(len({pgettext(contexte, n) for n in liste}), len(liste))
                self.assertEqual(len(set(annees())), 5)

    def test_police_des_pdf(self):
        for fichier in ("Figtree-Regular.ttf", "Figtree-Bold.ttf"):
            connus = TTFont(settings.BASE_DIR / "socle" / "polices" / fichier).getBestCmap()
            manquants = {c for c in "àèéìíòóùúÀÈÉÌÒÙáñÁÍÑÓÚüÜ¿¡ªºäöÄÖßëïËÏêçœ„“”‚‘’«»–—…€" if ord(c) not in connus}
            self.assertFalse(manquants, fichier)


class Traduit:
    """Traductions inventées : les tests ne dépendent pas du contenu des catalogues."""

    def traduire(self, code, textes):
        faux = mock.patch.dict(trans_real.translation(code)._catalog._catalogs[0], textes)
        faux.start()
        self.addCleanup(self.oublier)
        self.addCleanup(faux.stop)
        self.oublier()

    def oublier(self):
        for memoire in (langues.traductions, noms.noms_du_temps, noms._annees, noms._motif):
            memoire.cache_clear()


class LangueAfficheeTests(Traduit, Base):
    def langue(self, **entetes):
        page = self.client.get(reverse("connexion"), headers=entetes)
        return re.search(r'<html lang="(\w+)"', page.content.decode())[1], page

    def test_sans_connexion_celle_du_navigateur(self):
        code, page = self.langue(**{"accept-language": "pt, de-AT;q=0.8, en;q=0.5"})
        self.assertEqual(code, "de")
        self.assertIn("Accept-Language", page.headers["Vary"])
        self.assertContains(page, "github.com/liturgical-music-planner/lmp")

    def test_navigateur_inconnu_celle_de_l_instance(self):
        code, page = self.langue(**{"accept-language": "pt"})
        self.assertEqual(code, "fr")
        self.assertNotContains(page, "github.com/liturgical-music-planner/lmp")
        Instance.objects.update(langue="nl")
        self.assertEqual(self.langue()[0], "nl")

    def test_compte(self):
        compte = self.entrer(self.compte("ana@exemple.org"))
        accueil = lambda: self.client.get(reverse("profil"), headers={"accept-language": "de"})
        self.assertContains(accueil(), '<html lang="fr"')  # celle de l'instance, pas du navigateur
        Instance.objects.update(langue="it")
        self.assertContains(accueil(), '<html lang="it"')
        donnees = {"prenom": "Ana", "nom": "Test", "debut_semaine": 0, "langue": "es"}
        self.assertRedirects(self.client.post(reverse("profil"), donnees), reverse("profil"))
        compte.refresh_from_db()
        self.assertEqual(compte.langue, "es")
        self.assertContains(accueil(), '<html lang="es"')


class DestinataireTests(Traduit, Base):
    def test_notification_dans_la_langue_de_chacun(self):
        ana, luca = self.compte("ana@exemple.org"), self.compte("luca@exemple.org")
        Utilisateur.objects.filter(pk=luca.pk).update(langue="it")
        luca.refresh_from_db()
        texte = langues.plus_tard(lambda: date_format(date(2026, 1, 5), "j F"))
        Notification.objects.envoyer(Notification(destinataire=p, texte=texte) for p in (ana, luca))
        self.assertEqual(ana.notification_set.get().texte, "5 janvier")
        self.assertEqual(luca.notification_set.get().texte, "5 Gennaio")

    def test_journal_dans_celle_de_l_instance(self):
        self.traduire("it", {"Compte créé": "Account creato"})
        with override("it"):
            journaliser("x", langues.plus_tard(lambda: gettext("Compte créé")), "")
        self.assertEqual(Journal.objects.first().action, "Compte créé")
        Instance.objects.update(langue="it")
        journaliser("x", langues.plus_tard(lambda: gettext("Compte créé")), "")
        self.assertTrue(Journal.objects.filter(action="Account creato").exists())

    def test_mot_de_passe_oublie(self):
        compte = self.compte("ana@exemple.org")
        Utilisateur.objects.filter(pk=compte.pk).update(langue="de")
        with mock.patch("socle.forms.envoyer_compte") as envoi, self.captureOnCommitCallbacks(execute=True):
            envoi.side_effect = lambda *a: self.assertEqual(langues.get_language(), "de")
            self.client.post(reverse("password_reset"), {"email": "ana@exemple.org"}, headers={"accept-language": "es"})
        envoi.assert_called_once()


class InstallationTraduiteTests(Traduit, Base):
    installee = False

    def test_donnees_de_depart_dans_la_langue_choisie(self):
        self.traduire("it", {"modèle de droits\x04Organiste": "Organista (modello)", "fonction\x04Organiste": "Organista", "type d'office\x04Messe": "Messa", "moment de la célébration\x04Entrée": "Ingresso"})
        self.traduire("de", {"type d'office\x04Messe": "Heilige Messe"})
        Fonction.objects.filter(nom="Animateur").update(nom="Choix d'ici")
        donnees = {"jeton": settings.JETON_INSTALLATION, "email": "a@exemple.org", "prenom": "A", "nom": "B", "mot_de_passe1": "une-phrase-assez-longue-42", "mot_de_passe2": "une-phrase-assez-longue-42"}
        for etape in ("jeton", "identite", "email", "mot_de_passe"):
            self.client.post(reverse(f"installation_{etape}"), donnees, headers={"accept-language": "it"})
        self.assertEqual(Instance.objects.get().langue, "it")
        self.assertTrue(TypeOffice.objects.filter(nom="Messa").exists())
        self.assertTrue(Moment.objects.filter(nom="Ingresso").exists())
        self.assertEqual(set(Fonction.objects.values_list("nom", flat=True)), {"Choix d'ici", "Organista"})
        self.assertEqual(langues.modele_de_depart("default", "Organiste"), Group.objects.get(name="Organista (modello)"))
        self.client.post(reverse("installation_langue"), {"langue": "de"})
        self.assertEqual(Instance.objects.get().langue, "de")
        self.assertTrue(TypeOffice.objects.filter(nom="Heilige Messe").exists())


class CalendrierTraduitTests(Traduit, TestCase):
    TOUSSAINT = "Tous les Saints"

    def setUp(self):
        self.traduire("it", {self.TOUSSAINT: "Tutti i Santi", "année %s": "anno %s", "%s dimanche de l'Avent": "%s domenica di Avvento", "dimanche\x04%de": "%dª"})
        Instance.objects.update(langue="it")
        calendrier_base.importer()
        self.fete = Celebration.objects.get(cle="tous-les-saints")

    def test_base_importee_non_modifiee(self):
        self.assertEqual(self.fete.nom, "Tutti i Santi")
        for code in ("it", "fr"):  # changer ensuite de langue ne fait pas de la base un ajout de l'instance
            Instance.objects.update(langue=code)
            self.assertFalse(calendrier_base.modifiee(self.fete))
        self.fete.nom = "Ognissanti"
        self.assertTrue(calendrier_base.modifiee(self.fete))

    def test_reconnue_par_aelf(self):
        jour = date(2026, 11, 1)
        local = calendrier(jour, jour)[jour]
        self.assertEqual(local.nom, "Tutti i Santi")
        self.assertEqual(calendrier_aelf.reconnaitre(jour, "Tous les Saints", "solennite", local, []).cle, "tous-les-saints")

    def test_noms_saisis_et_recueils_remplis_dans_une_autre_langue(self):
        liste = noms.noms_liturgiques()
        self.assertEqual(noms.reconnaitre("2 domenica avvento, anno a", liste), "2ª domenica di Avvento, anno A")
        jour = date(2026, 12, 6)
        self.assertLessEqual({"2ª domenica di Avvento", "2e dimanche de l'Avent", "2e dimanche de l'Avent, année B"}, noms_du_jour(calendrier(jour, jour)[jour]))
        jour = date(2026, 11, 1)
        self.assertLessEqual({"Tutti i Santi", "Tous les Saints"}, noms_du_jour(calendrier(jour, jour)[jour]))

    def test_ordinaux_anglais(self):
        from planning.liturgie import anglais

        with override("en"):
            self.assertEqual([anglais(n) for n in (1, 2, 3, 4, 11, 12, 21, 33)], ["1st", "2nd", "3rd", "4th", "11th", "12th", "21st", "33rd"])
