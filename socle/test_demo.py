import os
import runpy
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from . import demo
from .emails import mail_configure
from .forms import ESSAIS_MAX
from .models import Journal, ReglageEmail, Utilisateur


class EmailDemoTests(TestCase):
    def test_aucun_email_ne_part(self):
        ReglageEmail.objects.create(pk=1, hote="smtp.exemple.org", identifiant="a@exemple.org")
        self.assertTrue(mail_configure())
        with patch.dict(os.environ, {"DEMO": "1"}):
            reglages = runpy.run_path(str(settings.BASE_DIR / "config" / "settings.py"))
        with override_settings(DEMO=True, EMAIL_BACKEND=reglages["EMAIL_BACKEND"]), patch("smtplib.SMTP") as serveur:
            self.assertFalse(mail_configure())
            self.assertEqual(mail.get_connection("socle.emails.EmailBackend").host, "")
            mail.send_mail("Sujet", "Texte", None, ["b@exemple.org"])
        serveur.assert_not_called()
        self.assertEqual(mail.outbox, [])


@override_settings(DEMO=True)
class ConsultationSeulementTests(TestCase):
    def setUp(self):
        self.compte = Utilisateur.objects.create(email=demo.CHEF, prenom="Dominique", nom="Martin")
        self.compte.set_password(demo.MDP)
        self.compte.save()

    def test_post_refuse(self):
        self.client.force_login(self.compte)
        reponse = self.client.post(reverse("profil"), {"prenom": "Autre", "nom": "Nom"})
        self.assertContains(reponse, "consultation seulement", status_code=403)
        self.compte.refresh_from_db()
        self.assertEqual(self.compte.prenom, "Dominique")
        jeton = reverse("acces_proposer", args=[demo.JETON_EXTERIEUR, 1])
        self.assertEqual(Client().post(jeton).status_code, 403)
        self.assertEqual(Client().post(reverse("password_reset"), {"email": demo.CHEF}).status_code, 403)

    def test_connexion_et_deconnexion(self):
        reponse = self.client.post(reverse("connexion"), {"username": demo.CHEF, "password": demo.MDP})
        self.assertRedirects(reponse, reverse("accueil"), fetch_redirect_response=False)
        self.assertRedirects(self.client.post(reverse("deconnexion")), reverse("connexion"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_connexion_garde_le_csrf(self):
        self.assertEqual(Client(enforce_csrf_checks=True).post(reverse("connexion")).status_code, 403)

    def test_encadre_seulement_en_demo(self):
        lien = reverse("acces", args=[demo.JETON_EXTERIEUR])
        reponse = self.client.get(reverse("connexion"))
        for texte in (demo.CHEF, demo.MUSICIEN, demo.MDP, lien):
            self.assertContains(reponse, texte)
        with override_settings(DEMO=False):
            reponse = self.client.get(reverse("connexion"))
            self.assertNotContains(reponse, demo.MDP)
            self.assertNotContains(reponse, lien)

    def test_echecs_ne_bloquent_pas_et_ne_sont_pas_journalises(self):
        cache.clear()
        self.addCleanup(cache.clear)
        avant = Journal.objects.count()
        for _ in range(ESSAIS_MAX):
            self.client.post(reverse("connexion"), {"username": demo.CHEF, "password": "faux"})
        reponse = self.client.post(reverse("connexion"), {"username": demo.CHEF, "password": demo.MDP})
        self.assertRedirects(reponse, reverse("accueil"), fetch_redirect_response=False)
        self.assertEqual(Journal.objects.count(), avant)
