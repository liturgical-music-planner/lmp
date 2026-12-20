from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from socle.demo import CHEF, JETON_EXTERIEUR, MDP, MUSICIEN
from socle.models import Utilisateur


@override_settings(DEMO=True)
class CommandeDemoTests(TestCase):
    def setUp(self):
        dossier = TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        self.medias = Path(dossier.name)
        reglage = override_settings(MEDIA_ROOT=dossier.name)
        reglage.enable()
        self.addCleanup(reglage.disable)

    def test_refus_hors_demonstration(self):
        Utilisateur.objects.create(email="a@exemple.org", prenom="A", nom="B")
        with override_settings(DEMO=False), self.assertRaises(CommandError):
            call_command("demo")
        self.assertEqual(Utilisateur.objects.count(), 1)

    def test_refus_compte_reel(self):
        Utilisateur.objects.create(email="quelquun@example.com", prenom="A", nom="B")
        with self.assertRaises(CommandError):
            call_command("demo")
        self.assertEqual(Utilisateur.objects.count(), 1)

    def test_deux_fois_puis_connexion_et_lien(self):
        call_command("demo", verbosity=0)
        comptes, fichiers = Utilisateur.objects.count(), sum(p.is_file() for p in self.medias.rglob("*"))
        call_command("demo", verbosity=0)
        self.assertEqual(Utilisateur.objects.count(), comptes)
        self.assertEqual(sum(p.is_file() for p in self.medias.rglob("*")), fichiers)
        for email in (CHEF, MUSICIEN):
            self.assertTrue(self.client.login(username=email, password=MDP))
            self.assertEqual(self.client.get(reverse("accueil")).status_code, 200)
            self.client.logout()
        reponse = self.client.get(reverse("acces", args=[JETON_EXTERIEUR]))
        self.assertEqual(reponse.status_code, 200)
        self.assertTrue(reponse.context["offices"])
